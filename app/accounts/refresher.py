from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Optional

import httpx

from .. import runtime
from ..security import now_ts
from . import oauth
from .models import TokenBundle, generate_keypair, normalize_device
from .store import (
    STATUS_ACTIVE,
    STATUS_COOLDOWN,
    STATUS_DISABLED,
    STATUS_INVALID,
    STATUS_RELOGIN,
    AccountRecord,
    AccountStore,
)

logger = logging.getLogger(__name__)

# 令牌只剩这么多时间时的刷新属于紧急情况，由刷新器自己的线程处理
URGENT_WINDOW = 600
# 刷新失败后的等待时间，逐次加长
FAILURE_BACKOFF = (300, 900, 3600, 21600)
# 上游判定「令牌与设备不匹配」时接口模块给出的原因
MISMATCH = "native: token device not match"


@dataclass
class RefreshResult:
    account_id: str
    ok: bool
    skipped: bool = False
    message: str = ""
    endpoint: str = ""
    retry_after: int = 0


class TokenRefresher:
    def __init__(
        self,
        store: AccountStore,
        *,
        refresh_window: int = 1800,
        interval: int = 300,
        transport: Optional[httpx.BaseTransport] = None,
        client_id: str = "ono9krqynydwx5",
        app_version: str = "3.4.38",
        ide_version: str = "3.4.38",
        ide_version_code: str = "20261216",
        use_device_info: bool = True,
        enabled: bool = True,
        shared: bool = False,
    ) -> None:
        self.store = store
        # shared=True 时同一账号的刷新锁同时走 SQLite，避免多个 worker 并发刷新
        self._shared = bool(shared)
        self.refresh_window = max(60, int(refresh_window))
        self.interval = max(30, int(interval))
        self.transport = transport
        self.client_id = client_id
        self.app_version = app_version
        self.ide_version = ide_version
        self.ide_version_code = ide_version_code
        self.use_device_info = use_device_info
        # 全局续期开关：关闭后不向上游换新令牌，也不排续期队列
        self.enabled = bool(enabled)
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _lock_for(self, account_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._locks.get(account_id)
            if lock is None:
                lock = threading.Lock()
                self._locks[account_id] = lock
            return lock

    # -- per-account memory ------------------------------------------------
    # 都存在数据库的设置表里，服务重启后仍然有效。

    def _setting(self, key: str, account_id: str) -> str:
        return self.store.db.get_setting(f"refresh:{key}:{account_id}")

    def _set_setting(self, key: str, account_id: str, value: str) -> None:
        self.store.db.set_setting(f"refresh:{key}:{account_id}", value)

    def _legacy_only(self, account_id: str) -> bool:
        """这个账号是否已确认不能用本设备的密钥刷新。

        登录或导入会带来新的令牌，那时这条记录会被清掉，重新尝试原生接口。
        """
        return self._setting("endpoint", account_id) == "legacy"

    def _retry_at(self, account_id: str) -> int:
        try:
            return int(self._setting("retry_at", account_id) or 0)
        except ValueError:
            return 0

    def _note_failure(self, account_id: str) -> int:
        try:
            failures = int(self._setting("failures", account_id) or 0) + 1
        except ValueError:
            failures = 1
        delay = FAILURE_BACKOFF[min(failures - 1, len(FAILURE_BACKOFF) - 1)]
        self._set_setting("failures", account_id, str(failures))
        self._set_setting("retry_at", account_id, str(now_ts() + delay))
        return delay

    def _note_success(self, account_id: str) -> None:
        self._set_setting("failures", account_id, "0")
        self._set_setting("retry_at", account_id, "0")

    def refresh(self, account_id: str, *, force: bool = False) -> RefreshResult:
        record = self.store.get(account_id)
        if not record:
            return RefreshResult(account_id, False, message="account not found")
        if record.status == STATUS_DISABLED:
            return RefreshResult(account_id, True, skipped=True, message="disabled")
        if not self.enabled:
            return RefreshResult(
                account_id, True, skipped=True, message="token refresh disabled"
            )

        lock = self._lock_for(account_id)
        acquired = lock.acquire(timeout=45)
        if not acquired:
            return RefreshResult(account_id, False, message="refresh already running")
        lease = ""
        if self._shared:
            name = f"refresh:{account_id}"
            owner = runtime.owner_id(f"refresh-{account_id}:")
            if not runtime.acquire_lock_wait(
                self.store.db, name, owner, ttl=120.0, timeout=45.0
            ):
                lock.release()
                return RefreshResult(
                    account_id, False, message="refresh already running"
                )
            lease = owner
        try:
            # Re-read after acquiring: another worker may have refreshed already.
            record = self.store.get(account_id)
            if not record:
                return RefreshResult(account_id, False, message="account removed")
            secrets = self.store.get_secrets(account_id)
            now = now_ts()
            if (
                not force
                and secrets.token_expires_at
                and secrets.token_expires_at - now > self.refresh_window
            ):
                return RefreshResult(account_id, True, skipped=True, message="not due")
            retry_at = self._retry_at(account_id)
            if not force and retry_at > now:
                return RefreshResult(
                    account_id,
                    True,
                    skipped=True,
                    message="waiting to retry",
                    retry_after=retry_at - now,
                )
            if not secrets.refresh_token:
                if secrets.token_expires_at and secrets.token_expires_at > now:
                    return RefreshResult(
                        account_id,
                        True,
                        skipped=True,
                        message="no refresh token; current token still valid",
                    )
                self.store.set_status(
                    account_id,
                    STATUS_RELOGIN,
                    "no refresh token",
                    actor="refresher",
                )
                return RefreshResult(
                    account_id, False, message="refresh token missing; re-login required"
                )

            logger.info("refreshing account %s", account_id)
            device = self.store.get_device(account_id)
            private_key = self.store.get_device_private_key(account_id)
            if device:
                device.private_key_pem = private_key
            if (
                not device
                or not device.device_name
                or not device.device_model
                or not device.public_key
                or not private_key
            ):
                device = normalize_device(
                    device.to_dict() if device else None,
                    app_version=self.app_version,
                    ide_version=self.ide_version,
                    ide_version_code=self.ide_version_code,
                )
                if not device.private_key_pem and private_key and device.public_key:
                    device.private_key_pem = private_key
                if not device.public_key or not device.private_key_pem:
                    device.public_key, device.private_key_pem = generate_keypair()
                self.store.set_device(account_id, device)
                private_key = (
                    device.private_key_pem
                    or self.store.get_device_private_key(account_id)
                )
            try:
                exchanged = oauth.exchange_refresh_token(
                    secrets.refresh_token,
                    client_id=record.client_id or self.client_id,
                    user_id=record.user_id,
                    host=record.host,
                    transport=self.transport,
                    device=device,
                    private_key_pem=private_key,
                    ide_version=self.app_version,
                    use_device_info=self.use_device_info,
                    skip_native=self._legacy_only(account_id),
                )
            except oauth.ImportError_ as exc:
                message = str(exc)
                retry_after = self._note_failure(account_id)
                auth_failure = any(
                    marker in message
                    for marker in (
                        "HTTP 400",
                        "HTTP 401",
                        "HTTP 403",
                        "invalid_grant",
                        "did not return a token",
                    )
                )
                if "HTTP 429" in message:
                    self.store.set_status(
                        account_id,
                        STATUS_COOLDOWN,
                        message,
                        cooldown_until=now + 300,
                        actor="refresher",
                    )
                elif auth_failure:
                    self.store.set_status(
                        account_id,
                        STATUS_RELOGIN,
                        message,
                        actor="refresher",
                    )
                else:
                    self.store.mark_error(account_id, message)
                # 429 与鉴权失败已经记了状态变更，这里按「续期」分类再记一条
                self.store.log_event(
                    account_id,
                    "token_refresh_failed",
                    message[:500] + (
                        f"（{max(1, retry_after // 60)} 分钟后重试）" if retry_after else ""
                    ),
                )
                return RefreshResult(
                    account_id, False, message=message, retry_after=retry_after
                )

            endpoint = str(exchanged.get("endpoint") or "legacy")
            native_error = str(exchanged.get("native_error") or "")
            if endpoint == "native":
                self._set_setting("endpoint", account_id, "native")
            elif native_error == MISMATCH:
                # 令牌不是用本设备的密钥签发的：以后不再反复尝试原生接口
                self._set_setting("endpoint", account_id, "legacy")
            self._note_success(account_id)
            tokens = TokenBundle(
                token=exchanged["token"],
                refresh_token=exchanged.get("refresh_token") or secrets.refresh_token,
                token_expires_at=exchanged.get("token_expires_at")
                or secrets.token_expires_at,
                refresh_expires_at=exchanged.get("refresh_expires_at")
                or secrets.refresh_expires_at,
            )
            self.store.update_tokens(account_id, tokens)
            if record.status in {STATUS_RELOGIN, STATUS_COOLDOWN}:
                self.store.set_status(
                    account_id, STATUS_ACTIVE, "", actor="refresher"
                )
            detail = f"endpoint={endpoint}"
            if endpoint == "legacy" and native_error == MISMATCH:
                detail = "endpoint=legacy (token not bound to this device)"
            elif endpoint == "legacy" and native_error:
                detail = f"endpoint=legacy ({native_error[:160]})"
            self.store.log_event(account_id, "token_refresh_ok", detail)
            logger.info("account %s token refreshed via %s", account_id, endpoint)
            return RefreshResult(
                account_id, True, message="refreshed", endpoint=endpoint
            )
        finally:
            if lease:
                runtime.release_lock(self.store.db, f"refresh:{account_id}", lease)
            lock.release()

    def due_accounts(self) -> list[AccountRecord]:
        if not self.enabled:
            return []
        now = now_ts()
        due: list[AccountRecord] = []
        for record in self.store.list():
            if record.status in {STATUS_DISABLED, STATUS_RELOGIN, STATUS_INVALID}:
                continue
            if not record.has_refresh_token:
                continue
            expiry = record.token_expires_at
            if expiry is None or expiry - now <= self.refresh_window:
                due.append(record)
        return due

    def refresh_due(self) -> list[RefreshResult]:
        """刷新窗口内的账号依次刷新，账号之间不加间隔。

        定时任务请用调度器，它会打乱顺序并在账号之间错峰。
        """
        results: list[RefreshResult] = []
        for record in self.due_accounts():
            results.append(self.refresh(record.id))
        return results

    def urgent_accounts(self) -> list[AccountRecord]:
        """令牌马上就过期的账号，等不到下一次定时刷新。"""
        if not self.enabled:
            return []
        now = now_ts()
        due: list[AccountRecord] = []
        for record in self.store.list():
            if record.status in {STATUS_DISABLED, STATUS_RELOGIN, STATUS_INVALID}:
                continue
            if not record.has_refresh_token or not record.token_expires_at:
                continue
            if record.token_expires_at - now <= URGENT_WINDOW:
                due.append(record)
        return due

    def clear_expired_cooldowns(self) -> None:
        now = now_ts()
        for record in self.store.list():
            if (
                record.status == STATUS_COOLDOWN
                and record.cooldown_until
                and record.cooldown_until <= now
            ):
                self.store.set_status(
                    record.id, STATUS_ACTIVE, "", actor="refresher"
                )

    def _loop(self) -> None:
        # 到期前的定时刷新由调度器按错峰方式处理；这里只兜底处理马上过期的令牌
        while not self._stop.is_set():
            try:
                self.clear_expired_cooldowns()
                for record in self.urgent_accounts():
                    self.refresh(record.id)
            except Exception:
                logger.exception("token refresher iteration failed")
            self._stop.wait(self.interval)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="token-refresher", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
            self._thread = None
