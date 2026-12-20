from __future__ import annotations

import os
import threading
import time
from typing import Iterable, Optional

# 共享模式下的在途租约：worker 定时续租，进程异常退出后最多这么久自动失效
INFLIGHT_TTL = 300
# 积分耗尽（1008/4008）的冷却时长：一天
CREDITS_COOLDOWN = 86400

from ..security import now_ts
from .store import (
    STATUS_ACTIVE,
    STATUS_COOLDOWN,
    STATUS_RELOGIN,
    AccountRecord,
    AccountStore,
)


class AccountRouter:
    """Sticky, capacity-aware account selection with failure cooldowns."""

    def __init__(
        self,
        store: AccountStore,
        *,
        affinity_ttl: int = 7 * 86400,
        cooldown: int = 300,
        rotation_idle_seconds: int = 1800,
        rotation_credit_share: float = 0.2,
        min_credits: float = 100.0,
        prefer_expiring: bool = True,
        expiring_window: int = 14 * 86400,
        shared: bool = False,
    ) -> None:
        self.store = store
        # shared=True 时在途计数写 SQLite（多 worker 共享容量），否则只放内存
        self._shared = bool(shared)
        self._rows: dict[str, list[int]] = {}
        self._rows_lock = threading.Lock()
        self.affinity_ttl = max(0, int(affinity_ttl))
        self.cooldown = max(30, int(cooldown))
        self.rotation_idle_seconds = max(0, int(rotation_idle_seconds))
        self.rotation_credit_share = max(0.0, min(1.0, float(rotation_credit_share)))
        # 最低积分闸值：低于它不再接新请求；还没刷新过积分的账号不受限
        self.min_credits = max(0.0, float(min_credits))
        # 临期优先：新对话优先挑有 14 天内到期积分的账号，先花会作废的额度
        self.prefer_expiring = bool(prefer_expiring)
        self.expiring_window = max(0, int(expiring_window))
        self._lock = threading.Lock()
        self._inflight: dict[str, int] = {}
        # 轮转游标按候选账号集合分开记：两个账号池各自轮转，互不拨动对方的顺序
        self._cursors: dict[str, int] = {}

    def active(self, allowed: Optional[Iterable[str]] = None) -> list[AccountRecord]:
        """可用账号；传 allowed 时只返回白名单内的账号。

        Key 级账号绑定用：白名单为空表示不限，非空时即使别的账号健康也不参与。
        积分低于闸值的账号不接新请求；没有余额记录的账号放行，避免新导入的
        账号在首次积分刷新前被挡在门外。
        """

        now = now_ts()
        whitelist = set(allowed) if allowed is not None else None
        result: list[AccountRecord] = []
        for record in self.store.list():
            if whitelist is not None and record.id not in whitelist:
                continue
            if record.status == STATUS_ACTIVE:
                # 账号级「模型请求」关闭时只停止对外供模型，签到与刷新照常
                if record.model_requests_enabled:
                    result.append(record)
                continue
            if (
                record.status == STATUS_COOLDOWN
                and record.cooldown_until
                and record.cooldown_until <= now
            ):
                # Cooldowns expire on their own; do not wait for the refresher.
                self.store.set_status(
                    record.id, STATUS_ACTIVE, "", actor="account-router"
                )
                record.status = STATUS_ACTIVE
                record.status_reason = ""
                record.cooldown_until = None
                result.append(record)
        if self.min_credits > 0 and result:
            balances = self.store.credit_balances()
            result = [
                record
                for record in result
                if balances.get(record.id) is None
                or balances[record.id] >= self.min_credits
            ]
        return result

    def acquire(self, account_id: str) -> None:
        if self._shared:
            now = int(time.time())
            with self.store.db.tx() as conn:
                cursor = conn.execute(
                    "INSERT INTO account_inflight(account_id, owner_pid, created_at, "
                    "expires_at) VALUES(?,?,?,?)",
                    (account_id, os.getpid(), now, now + INFLIGHT_TTL),
                )
                row_id = int(cursor.lastrowid or 0)
            with self._rows_lock:
                self._rows.setdefault(account_id, []).append(row_id)
            return
        with self._lock:
            self._inflight[account_id] = self._inflight.get(account_id, 0) + 1

    def release(self, account_id: str) -> None:
        if self._shared:
            row_id: Optional[int] = None
            with self._rows_lock:
                rows = self._rows.get(account_id) or []
                if rows:
                    row_id = rows.pop()
                    if not rows:
                        self._rows.pop(account_id, None)
            try:
                with self.store.db.tx() as conn:
                    if row_id:
                        conn.execute(
                            "DELETE FROM account_inflight WHERE id = ?", (row_id,)
                        )
                    else:
                        # 本地没有记录（例如进程重启后兜底）：删掉自己名下最近的一条
                        conn.execute(
                            "DELETE FROM account_inflight WHERE id IN ("
                            "SELECT id FROM account_inflight WHERE account_id = ? "
                            "AND owner_pid = ? ORDER BY id DESC LIMIT 1)",
                            (account_id, os.getpid()),
                        )
            except Exception:
                pass
            return
        with self._lock:
            current = self._inflight.get(account_id, 0)
            if current <= 1:
                self._inflight.pop(account_id, None)
            else:
                self._inflight[account_id] = current - 1

    def inflight(self, account_id: str) -> int:
        if self._shared:
            try:
                return self._inflight_counts().get(account_id, 0)
            except Exception:
                return 0
        with self._lock:
            return self._inflight.get(account_id, 0)

    def _inflight_counts(self) -> dict[str, int]:
        """各账号当前有效的在途请求数（已扣除过期租约）。"""

        now = int(time.time())
        with self.store.db.read() as conn:
            rows = conn.execute(
                "SELECT account_id, COUNT(*) AS n FROM account_inflight "
                "WHERE expires_at > ? GROUP BY account_id",
                (now,),
            ).fetchall()
        return {str(row["account_id"]): int(row["n"] or 0) for row in rows}

    def touch_leases(self) -> None:
        """给自己的在途请求续租，避免长流式请求被当成过期记录清掉。"""

        if not self._shared:
            return
        with self._rows_lock:
            ids = [row_id for rows in self._rows.values() for row_id in rows]
        if not ids:
            return
        expires = int(time.time()) + INFLIGHT_TTL
        placeholders = ",".join("?" for _ in ids)
        try:
            with self.store.db.tx() as conn:
                conn.execute(
                    f"UPDATE account_inflight SET expires_at = ? WHERE id IN ({placeholders})",
                    (expires, *ids),
                )
        except Exception:
            pass

    def choose(
        self,
        *,
        preferred: str = "",
        exclude: Iterable[str] = (),
        allowed: Optional[Iterable[str]] = None,
    ) -> Optional[AccountRecord]:
        excluded = set(exclude)
        records = [
            record for record in self.active(allowed) if record.id not in excluded
        ]
        if not records:
            return None
        by_id = {record.id: record for record in records}
        if preferred and preferred in by_id:
            # A conversation must keep its account even when that account is
            # momentarily busy; tool state is more important than balance.
            return by_id[preferred]

        if self._shared:
            try:
                inflight = self._inflight_counts()
            except Exception:
                inflight = {}
        else:
            with self._lock:
                inflight = dict(self._inflight)
        with self._lock:
            scope = ",".join(sorted(record.id for record in records))
            cursor = self._cursors.get(scope, 0)
        capacities = {
            record.id: max(
                1,
                int(record.concurrency_limit or self.store.default_concurrency),
            )
            for record in records
        }
        balances = self.store.credit_balances()
        expiring = (
            self.store.expiring_accounts(self.expiring_window)
            if self.prefer_expiring
            else {}
        )
        index_of = {record.id: index for index, record in enumerate(records)}
        total = len(records)

        def rank(record: AccountRecord) -> tuple:
            """新对话的选号优先级：临期最近 → 积分最多 → 并发最少 → 轮转顺序。"""

            expire_at = expiring.get(record.id)
            # 有临期积分的账号排前面，到期越早越优先；没有临期包的排后面
            expiry_key = (0, expire_at) if expire_at else (1, 0)
            balance = balances.get(record.id)
            # 积分越多越优先；没有余额记录的按 0 处理
            credit_key = -(float(balance) if balance is not None else 0.0)
            load_key = inflight.get(record.id, 0)
            # 前三项都相同时按游标顺序，避免每次都落在同一批账号上
            offset = (index_of[record.id] - cursor) % total if total else 0
            return (expiry_key, credit_key, load_key, offset)

        ordered = sorted(records, key=rank)
        # 并发已满的账号直接排除；全都满时退回当前最空闲的账号，避免整站无号可用
        chosen = next(
            (
                record
                for record in ordered
                if inflight.get(record.id, 0) < capacities[record.id]
            ),
            None,
        )
        if chosen is None:
            chosen = min(ordered, key=lambda record: inflight.get(record.id, 0))
        index = index_of[chosen.id]
        with self._lock:
            self._cursors[scope] = (index + 1) % max(1, len(records))
        return chosen

    def affinity(self, conversation_key: str) -> Optional[str]:
        return self.store.conversation_account(
            conversation_key,
            max_age=self.affinity_ttl,
        )

    def affinity_or_rotate(self, conversation_key: str) -> Optional[str]:
        """对话绑定的账号；该轮转时返回 None 让调用方重新选号。

        两种轮转条件：

        1. 空闲太久。实测同一段前缀隔 9 小时仍能命中缓存，所以阈值给到
           半小时；真正该换的是长时间没动、缓存大概已经凉了的对话。
        2. 这个对话已经把该账号的积分消耗掉一大截。与缓存无关，纯粹是
           别让一个长任务把单个账号的额度吃干。

        连续任务（两次请求间隔很短）一律保持粘性，否则工具调用链会因为
        换号而丢掉上下文。
        """

        bound = self.store.conversation_affinity(conversation_key)
        if bound is None:
            return None
        account_id, updated_at = bound
        if self.affinity_ttl > 0 and now_ts() - updated_at > self.affinity_ttl:
            self.store.unbind_conversation_account(conversation_key)
            return None
        if self.rotation_idle_seconds > 0:
            idle = now_ts() - updated_at
            if idle > self.rotation_idle_seconds:
                return None
        # 余额已经见底：不再保持粘性，交给选号换一个还有额度的账号，
        # 否则缓存里的余额还没刷新时会一直撞在一个耗尽的账号上。
        balance = self.store.account_credit_balance(account_id)
        if balance is not None and balance <= 0:
            return None
        if self.rotation_credit_share > 0:
            used = self.store.conversation_credits(conversation_key, account_id)
            if used > 0 and balance is not None:
                if used >= balance * self.rotation_credit_share:
                    return None
        return account_id

    def bind(self, conversation_key: str, account_id: str) -> None:
        purge_before = (
            now_ts() - self.affinity_ttl if self.affinity_ttl > 0 else 0
        )
        self.store.bind_conversation_account(
            conversation_key,
            account_id,
            purge_before=purge_before,
        )

    def mark_failure(
        self,
        account: AccountRecord,
        status_code: int,
        reason: str,
    ) -> None:
        reason = str(reason or "")[:500]
        # 原因统一带上状态码：账号页据此显示「冷却（429）」，不用打开详情猜。
        if status_code <= 0:
            detail = reason or "连接失败"
        elif "HTTP " not in reason:
            detail = f"HTTP {status_code} {reason}".strip()
        else:
            detail = reason
        if status_code in {401, 403}:
            self.store.set_status(
                account.id,
                STATUS_RELOGIN,
                detail,
                actor="account-router",
            )
            return
        if status_code == 429 or status_code >= 500 or status_code in {0, 502, 503, 504}:
            self.store.set_status(
                account.id,
                STATUS_COOLDOWN,
                detail,
                cooldown_until=now_ts() + self.cooldown,
                actor="account-router",
            )

    def mark_credits_exhausted(self, account: AccountRecord, reason: str) -> None:
        """积分耗尽（1008/4008）：冷却一天，选号会跳过它。"""

        self.store.set_status(
            account.id,
            STATUS_COOLDOWN,
            str(reason or "积分不足")[:500],
            cooldown_until=now_ts() + CREDITS_COOLDOWN,
            actor="account-router",
        )
