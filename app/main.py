from __future__ import annotations

import asyncio
import io
import ipaddress
import json
import logging
import os
import re
import threading
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .accounts import importer, oauth
from .accounts.router import AccountRouter
from .accounts.models import (
    ImportedAccount,
    build_device,
    generate_keypair,
    normalize_device,
)
from .accounts.refresher import TokenRefresher
from .upstream.aha_register import register_device as register_aha_device
from .accounts.store import (
    ACCOUNT_EVENT_LIMIT,
    STATUS_ACTIVE,
    STATUS_DISABLED,
    AccountStore,
)
from .admin import AdminStore, LoginLimiter
from . import update as update_service
from . import checkin as checkin_service
from . import maintenance as maintenance_service
from .model_health import ModelHealthStore, probe_all
from .pools import PoolStore
from .media_gen import MediaService
from .admin_console import create_admin_console_router
from .api.openai_routes import create_openai_router, detached_models_for
from .api import responses_routes
from .api_keys import ApiKeyStore
from .admin_tokens import AdminTokenStore, TOKEN_PREFIX
from .config import Config
from .db import Database
from . import import_handoff
from . import runtime
from . import restart as restart_module
from . import features
from . import fingerprint
from .events import EventBus
from .oneclick import build_bat
from .security import (
    SecretBox,
    client_ip,
    jwt_expiry,
    jwt_user_id,
    new_token,
    now_ts,
)
from .upstream import catalog
from .upstream import model_catalog
from .upstream import native_agent

logger = logging.getLogger("trae_mouth")
VERSION = "1.8.1"
BOOT_ID = os.environ.get("TRAE_MOUTH_BOOT_ID", "").strip() or uuid.uuid4().hex

SESSION_COOKIE = "tm_session"
CSRF_COOKIE = "tm_csrf"


# --------------------------------------------------------------------------
# request models
# --------------------------------------------------------------------------
class SetupBody(BaseModel):
    username: str = "admin"
    password: str


class LoginBody(BaseModel):
    username: str = "admin"
    password: str


class ImportLocalBody(BaseModel):
    path: str = ""
    # 导入的账号放进哪个池；空表示未分组
    pool_id: str = ""


class ManualImportBody(BaseModel):
    token: str = ""
    refresh_token: str = ""
    user_id: str = ""
    host: str = ""
    client_id: str = ""
    label: str = ""
    username: str = ""
    pool_id: str = ""


class JsonImportBody(BaseModel):
    # 扁平导出 JSON 里的 accounts 数组，前端解析后原样提交
    accounts: list[Any] = Field(default_factory=list)
    # 导入的账号放进哪个池；空表示未分组
    pool_id: str = ""


class ExportAccountsBody(BaseModel):
    account_ids: list[str] = Field(default_factory=list)
    # 导出后是否停用所选账号
    disable: bool = False


class CodeBody(BaseModel):
    ttl: Optional[int] = Field(default=None, ge=30, le=86400)
    # 用这个导入码进来的账号放进哪个池；空表示未分组
    pool_id: str = ""


class CodeCheckBody(BaseModel):
    import_code: str


class PatchAccountBody(BaseModel):
    label: Optional[str] = None
    note: Optional[str] = None
    disabled: Optional[bool] = None
    concurrency_limit: Optional[int] = Field(default=None, ge=1, le=32)
    model_requests_enabled: Optional[bool] = None
    # 不传 = 不动；传空字符串 = 移出所有池（未分组）
    pool_id: Optional[str] = None


class PoolCreateBody(BaseModel):
    name: str = ""
    note: str = ""


class PoolPatchBody(BaseModel):
    name: Optional[str] = None
    note: Optional[str] = None
    checkin_enabled: Optional[bool] = None


class AccountOrderBody(BaseModel):
    ids: list[str] = Field(default_factory=list)


class RegisterDevicesBody(BaseModel):
    account_ids: list[str] = Field(default_factory=list)
    force: bool = False


class PasswordBody(BaseModel):
    current_password: str
    new_password: str


class ApiKeyCreateBody(BaseModel):
    name: str = ""
    note: str = ""
    # 自定义密钥；留空则随机生成，填写时必须大于 8 位
    key: str = ""
    scopes: str = "chat,models"
    allowed_ips: str = ""
    # 账号绑定：空列表 = 全部账号；非空时该 Key 只在这些账号里挑号
    allowed_accounts: list[str] = Field(default_factory=list)
    # 服务账号池：非空时该 Key 只用这个池里的账号
    pool_id: str = ""
    quota_tokens: int = Field(default=0, ge=0)
    quota_requests: int = Field(default=0, ge=0)
    expires_at: Optional[int] = None


class AccessTokenCreateBody(BaseModel):
    name: str = ""
    scope: str = "readonly"
    expires_at: Optional[int] = None


class AccessTokenPatchBody(BaseModel):
    name: Optional[str] = None
    scope: Optional[str] = None
    enabled: Optional[bool] = None
    expires_at: Optional[int] = None


class CompatKeyCreateBody(BaseModel):
    name: str = ""
    expires_at: Optional[int] = None
    max_ips: int = 0
    quota_credit: int = 0


class CompatKeyPatchBody(BaseModel):
    name: Optional[str] = None
    expires_at: Optional[int] = None
    enabled: Optional[bool] = None


class ModelHealthToggleBody(BaseModel):
    # 必须定义在模块层：create_app 里的局部类无法被延迟求值的注解解析，
    # FastAPI 会把 body 参数当成查询参数，请求一律 422
    enabled: Optional[bool] = None
    models: Optional[list[str]] = None


class ApiKeyPatchBody(BaseModel):
    name: Optional[str] = None
    note: Optional[str] = None
    scopes: Optional[str] = None
    allowed_ips: Optional[str] = None
    allowed_accounts: Optional[list[str]] = None
    # 不传 = 不动；传空字符串 = 不限定账号池
    pool_id: Optional[str] = None
    quota_tokens: Optional[int] = Field(default=None, ge=0)
    quota_requests: Optional[int] = Field(default=None, ge=0)
    expires_at: Optional[int] = None
    disabled: Optional[bool] = None


class PublicOAuthBody(BaseModel):
    import_code: str
    callback: dict[str, Any] = Field(default_factory=dict)
    device: Optional[dict[str, Any]] = None
    client_id: str = ""
    auth_url: str = ""
    login_trace_id: str = ""
    helper_version: str = ""


class PublicRegisterDeviceBody(BaseModel):
    import_code: str
    device: dict[str, Any] = Field(default_factory=dict)


class PublicStorageBody(BaseModel):
    import_code: str
    encrypted_value: str
    edition: str = "cn"
    storage_path: str = ""
    server_data: str = ""
    source: str = "local_storage"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _is_loopback(request: Request) -> bool:
    host = request.client.host if request.client else ""
    return host in {"127.0.0.1", "::1", "localhost"} or host.startswith("127.")


def _cookie_secure(request: Request, config: Config) -> bool:
    """会话 cookie 是否带 Secure。auto 按请求协议判断。

    反代终止 TLS 时由 X-Forwarded-Proto 告知原始协议；该头是普通请求头，
    只在 TCP 对端是可信代理（本机回环）时才采信，避免直连请求伪造它。
    这样同一进程可以同时服务内网 http 和公网 https。
    """

    setting = str(getattr(config, "cookie_secure", "auto")).lower()
    if setting in {"1", "true"}:
        return True
    if setting in {"0", "false"}:
        return False
    scheme = request.url.scheme
    if config.trust_proxy and _is_loopback(request):
        forwarded = request.headers.get("x-forwarded-proto", "")
        proto = forwarded.split(",")[0].strip().lower()
        if proto:
            scheme = proto
    return scheme == "https"


def _warn_insecure_cookie(request: Request, config: Config) -> None:
    """反代已就位但 cookie 没带 Secure 时明确告警，避免"以为安全其实没有"。"""

    if str(getattr(config, "cookie_secure", "auto")).lower() in {"0", "false"}:
        return
    if _cookie_secure(request, config):
        return
    proxy_headers = ("x-forwarded-for", "x-real-ip", "x-forwarded-host")
    if not any(request.headers.get(name) for name in proxy_headers):
        return
    logger.warning(
        "session cookie is not marked Secure, but the request came through a "
        "reverse proxy; make sure X-Forwarded-Proto: https is passed upstream"
    )


_SAFE_HOST = re.compile(r"^[A-Za-z0-9._\-]+(?::\d{1,5})?$")


def _relay_base(request: Request, config: Config) -> str:
    if config.public_base_url:
        return config.public_base_url
    proto = request.url.scheme
    host = request.headers.get("host", "")
    if config.trust_proxy:
        proto = request.headers.get("x-forwarded-proto", proto).split(",")[0].strip()
        host = request.headers.get("x-forwarded-host", host).split(",")[0].strip()
    # Host 会写进下载的 .bat / .sh，只接受主机名[:端口] 形式，
    # 防止伪造 Host 注入命令或把助手指到外部地址
    if host and not _SAFE_HOST.match(host):
        host = ""
    base = f"{proto}://{host}".rstrip("/") if host else str(request.base_url).rstrip("/")
    parsed = urlsplit(base)
    if parsed.hostname in {"0.0.0.0", "::", "[::]"}:
        port = f":{parsed.port}" if parsed.port else ""
        base = urlunsplit((parsed.scheme, f"127.0.0.1{port}", "", "", ""))
    return base.rstrip("/")


def _set_session(
    response: Response,
    request: Request,
    config: Config,
    session: str,
    csrf: str,
) -> None:
    max_age = config.session_ttl
    secure = _cookie_secure(request, config)
    response.set_cookie(
        SESSION_COOKIE,
        session,
        max_age=max_age,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )
    response.set_cookie(
        CSRF_COOKIE,
        csrf,
        max_age=max_age,
        httponly=False,
        samesite="lax",
        secure=secure,
        path="/",
    )


def _clear_session(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")


def _device_marker(store: AccountStore, account_id: str) -> str:
    try:
        return str(store.db.get_setting(f"device:mode:{account_id}") or "")
    except Exception:
        return ""


def _set_device_marker(store: AccountStore, account_id: str, mode: str) -> None:
    try:
        store.db.set_setting(f"device:mode:{account_id}", mode)
    except Exception:
        logger.debug("failed to persist device mode marker", exc_info=True)


def _device_registered(store: AccountStore, account_id: str) -> str:
    try:
        return str(store.db.get_setting(f"device:registered:{account_id}") or "")
    except Exception:
        return ""


def _set_device_registered(
    store: AccountStore, account_id: str, value: str
) -> None:
    try:
        store.db.set_setting(f"device:registered:{account_id}", value)
    except Exception:
        logger.debug("failed to persist device registered marker", exc_info=True)


def _simulated_device(config: Config, existing=None, private_key: str = ""):
    """生成一套格式对齐官方、内部自洽的模拟设备；尽量沿用已有 web_id 与密钥。"""

    device = build_device(
        app_version=config.native_app_version,
        ide_version=config.ide_version,
        ide_version_code=config.ide_version_code,
    )
    if existing is not None:
        if existing.web_id:
            device.web_id = existing.web_id
        if existing.public_key and private_key:
            device.public_key = existing.public_key
            device.private_key_pem = private_key
    return device


def _is_simulated_device(device: Any) -> bool:
    if device is None:
        return False
    if not re.fullmatch(r"[0-9]{10,16}", str(device.device_id or "")):
        return False
    if not re.fullmatch(r"[0-9a-fA-F]{64}", str(device.machine_id or "")):
        return False
    return bool(
        device.device_name
        and device.device_model
        and device.device_manufacturer
        and device.cpu_brand
    )


def _register_simulated_device(device: Any) -> tuple[bool, str]:
    """向 AHA 注册模拟设备，拿到上游认可的合法 device_id。"""

    try:
        device_id = register_aha_device(device)
    except Exception as exc:
        logger.warning("failed to register simulated device upstream", exc_info=True)
        return False, str(exc)[:200]
    if not device_id:
        return False, "empty device id"
    device.device_id = str(device_id)
    return True, ""


def _ensure_local_device(store: AccountStore, account_id: str, config: Config):
    """只维护本地模拟设备档案，不发上游请求（模型请求链路用）。

    新生成的设备号未被上游 AHA 认可，登记为未注册；需要补注册时走导入
    链路或账号页「设备注册」，避免请求时同步注册拖长首字。
    """

    device = store.get_device(account_id)
    private_key = store.get_device_private_key(account_id)
    marker = _device_marker(store, account_id)
    if marker == "imported" and device is not None:
        # 从 JSON 导入的真实设备与密钥：原样使用，不替换成模拟设备
        device.private_key_pem = private_key
        return device
    if marker != "simulate" or not _is_simulated_device(device):
        # 每账号独立模拟设备：格式对齐官方且整套档案自洽；首次生成后持久化，
        # 重启与刷新都不再变化，避免设备号漂移触发绑定校验。
        device = _simulated_device(config, device, private_key)
        store.set_device(account_id, device)
        _set_device_marker(store, account_id, "simulate")
        _set_device_registered(store, account_id, "0")
        return device
    changed = False
    if (
        device.ide_version != config.ide_version
        or device.ide_version_code != config.ide_version_code
    ):
        device.ide_version = config.ide_version
        device.ide_version_code = config.ide_version_code
        changed = True
    if not device.public_key or not private_key:
        device.public_key, device.private_key_pem = generate_keypair()
        changed = True
    if changed:
        store.set_device(account_id, device)
    device.private_key_pem = store.get_device_private_key(account_id)
    return device


def _ensure_device(store: AccountStore, account_id: str, config: Config):
    """导入瞬间 / 账号页用：本地档案缺失时生成并向上游 AHA 注册。"""

    device = store.get_device(account_id)
    marker = _device_marker(store, account_id)
    if marker == "simulate" and _is_simulated_device(device):
        return _ensure_local_device(store, account_id, config)
    # 每账号独立模拟设备：格式对齐官方且整套档案自洽，并向上游注册换取合法设备号；
    # 首次生成后持久化，重启与刷新都不再变化，避免设备号漂移触发绑定校验。
    device = _ensure_local_device(store, account_id, config)
    ok, _error = _register_simulated_device(device)
    if ok:
        logger.info(
            "account %s simulated device registered upstream: %s",
            account_id,
            device.device_id,
        )
    else:
        logger.warning(
            "account %s simulated device kept local id after register failure: %s",
            account_id,
            device.device_id,
        )
    store.set_device(account_id, device)
    _set_device_registered(store, account_id, "1" if ok else "0")
    return device


def _register_account_device(
    store: AccountStore,
    account_id: str,
    config: Config,
    *,
    force: bool = True,
) -> tuple[bool, Any, str]:
    """Force-register (or first-create) a simulated device for one account."""

    device = store.get_device(account_id)
    private_key = store.get_device_private_key(account_id)
    marker = _device_marker(store, account_id)
    registered = _device_registered(store, account_id)
    if marker != "simulate" or not _is_simulated_device(device):
        device = _simulated_device(config, device, private_key)
    elif not force and registered == "1":
        return True, device, ""
    ok, error = _register_simulated_device(device)
    store.set_device(account_id, device)
    _set_device_marker(store, account_id, "simulate")
    _set_device_registered(store, account_id, "1" if ok else "0")
    if ok:
        logger.info(
            "account %s simulated device registered upstream: %s",
            account_id,
            device.device_id,
        )
    else:
        logger.warning(
            "account %s simulated device register failed: %s", account_id, error
        )
    return ok, device, error


def _device_status(
    device: Any, marker: str, registered: str
) -> str:
    if marker == "imported" and device is not None:
        return "registered"
    if marker == "simulate" and _is_simulated_device(device):
        if registered == "1":
            return "registered"
        if registered == "0":
            return "unregistered"
        return "unknown"
    return "unregistered"


def _import_device(config: Config):
    return _simulated_device(config)


def _import_kwargs(config: Config) -> dict[str, Any]:
    return {
        "default_client_id": config.trae_client_id,
        "default_host": config.trae_auth_host,
        "app_version": config.login_app_version,
        "ide_version": config.ide_version,
        "ide_version_code": config.ide_version_code,
    }


# --------------------------------------------------------------------------
# app factory
# --------------------------------------------------------------------------
def _acquire_instance_lock(path: os.PathLike[str] | str) -> int:
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"1")
        os.lseek(fd, 0, os.SEEK_SET)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise RuntimeError(
            "another Trae Mouth instance is already using this data directory"
        ) from exc
    return fd


def _release_instance_lock(fd: int) -> None:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        os.close(fd)


PERSISTED_SETTING_KEYS = (
    "global_ide",
    "models_list_ide",
    "models_list_solo",
    "models_list_remote",
    "models_list_work",
    "native_tools",
    "native_v5",
    "auto_update",
    "auto_update_scope",
    "default_concurrency",
    "account_cooldown",
    "account_failover_limit",
    "min_account_credits",
    "prefer_expiring_credits",
    "refresh_device_info",
    "token_refresh_enabled",
    "native_interval",
    "native_retries",
    "account_rotation_credit_share",
    "first_token_timeout",
    "billing_window_seconds",
    "billing_scan_seconds",
    "model_catalog_ttl",
    "refresh_interval",
    "reasoning_as_content",
    "strict_tool_args",
    "native_early_tool_header",
    "prewarm_catalogs",
    "fingerprint_clean",
    "max_request_bytes",
    "tool_result_max_chars",
    "history_max_chars",
    "history_max_messages",
    "native_history_ratio",
    "text_history_ratio",
    "model_gateway",
    "web_api_base",
    "checkin_auto",
    "checkin_auto_time",
    "checkin_ungrouped",
    "account_stagger_seconds",
    "account_jitter_seconds",
    "token_refresh_margin_hours",
    "keepalive_time",
    "credit_refresh_times",
    "catalog_refresh_time",
    # 版本号与各通道版本码（上游用 VersionCode 查模型配置分区）
    "ide_version",
    "ide_version_code",
    "solo_version_code",
    "remote_version_code",
    "work_version_code",
)


def _apply_persisted_settings(config: Config, db: Database) -> None:
    for key in PERSISTED_SETTING_KEYS:
        raw = db.get_setting("config:" + key)
        if raw == "":
            continue
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if hasattr(config, key):
            setattr(config, key, value)
    # 旧默认 120 万字符会让 1M 上下文的会话在约 40 万 token 就被裁。恰好
    # 等于旧默认的值视为未设置，迁到 0（只按模型上下文算）；显式设置过
    # 其它值的不动。
    if int(getattr(config, "history_max_chars", 0) or 0) == 1200000:
        config.history_max_chars = 0
        db.set_setting("config:history_max_chars", json.dumps(0))
    # 提前量按小时设置，刷新器用的是秒。只有在没有显式配置
    # TRAE_MOUTH_REFRESH_WINDOW、或数据库里存过提前量时才重算，
    # 否则环境变量会永远失效。
    margin_saved = db.get_setting("config:token_refresh_margin_hours") != ""
    if margin_saved or not os.environ.get("TRAE_MOUTH_REFRESH_WINDOW"):
        hours = int(getattr(config, "token_refresh_margin_hours", 24) or 24)
        config.refresh_window = max(1, min(24 * 14, hours)) * 3600


WEB_CATALOG_GROUPS = ("remote", "work")


def _merge_snapshots(
    ide: Optional[dict[str, Any]], web: Optional[dict[str, Any]]
) -> Optional[dict[str, Any]]:
    """把 IDE 与 Web 两份快照拼成一份目录。

    IDE 快照是主体；Web 快照只补两件事：非 IDE 通道用的 remote/work 分组，
    以及比 IDE 更完整的推理档位。
    """
    if not isinstance(ide, dict) and not isinstance(web, dict):
        return None
    base: dict[str, Any] = {
        "groups": {},
        "errors": {},
        "fetched_at": 0,
        "model_count": 0,
    }
    for source in (web, ide):
        if not isinstance(source, dict):
            continue
        groups = base["groups"]
        for key, group in (source.get("groups") or {}).items():
            if isinstance(group, dict):
                groups[key] = group
        if isinstance(source.get("errors"), dict):
            base["errors"].update(source["errors"])
        base["fetched_at"] = max(
            int(base["fetched_at"]), int(source.get("fetched_at") or 0)
        )
    web_groups = (web or {}).get("groups") or {}
    web_models: dict[str, Mapping[str, Any]] = {}
    for key in ("ide", "solo"):
        for model in (web_groups.get(key) or {}).get("models") or []:
            if isinstance(model, Mapping):
                name = str(model.get("config_name") or "")
                if name:
                    web_models.setdefault(name, model)
    if web_models:
        # IDE 自己给的档位常常不全（只剩 high），Web 目录里的才是完整档位
        for key in ("ide", "solo"):
            group = base["groups"].get(key)
            if not isinstance(group, dict):
                continue
            for model in group.get("models") or []:
                if not isinstance(model, dict):
                    continue
                reasoning = model.get("reasoning") or {}
                hint = (
                    web_models.get(str(model.get("config_name") or "")) or {}
                ).get("reasoning") or {}
                if reasoning.get("supported") and hint.get("levels"):
                    model["reasoning"] = dict(hint)
    base["model_count"] = sum(
        int(group.get("model_count") or 0)
        for group in base["groups"].values()
        if isinstance(group, dict)
    )
    return base


async def _scheduled_update_check(config: Optional[Config] = None) -> None:
    # 容器部署禁止自更新时无需联网检查：避免每次启动/每小时打 GitHub。
    if config is not None and getattr(config, "disable_self_update", False):
        return
    # 启动后先等一分钟再查，避免重启瞬间打 GitHub；之后每小时检查一次
    await asyncio.sleep(60)
    db = Database(config.db_path) if config is not None else None
    while True:
        delay = 3600
        try:
            if db is not None and getattr(config, "auto_update", False):
                # 自动更新：有允许范围内的新版本、但最近还有请求在处理时，几分钟后再看
                status, idle, latest = await asyncio.to_thread(
                    update_service.auto_update_once, config, db, VERSION
                )
                if status == "postponed":
                    delay = 300
                if status != "none":
                    logger.info(
                        "auto update %s: target=%s idle_seconds=%.0f",
                        status,
                        latest,
                        idle,
                    )
            else:
                await asyncio.to_thread(update_service.check_update, VERSION, force=True)
        except Exception:
            logger.exception("scheduled update check failed")
        await asyncio.sleep(delay)


async def _auto_checkin_loop(service: Any) -> None:
    auto = checkin_service.AutoCheckin(service)
    while True:
        await asyncio.sleep(20)
        try:
            await auto.tick()
        except Exception:
            logger.exception("auto check-in failed")


async def _maintenance_loop(service: Any) -> None:
    while True:
        await asyncio.sleep(20)
        try:
            await service.tick()
        except Exception:
            logger.exception("account maintenance failed")


async def _billing_poll_loop(service: Any, config: Config) -> None:
    """按「轮询间隔」持续跑账单兜底检查；默认每 5 秒一次。"""
    while True:
        interval = max(1, int(getattr(config, "billing_scan_seconds", 5) or 5))
        await asyncio.sleep(interval)
        try:
            await service.poll_billing()
        except Exception:
            logger.exception("billing poll failed")


async def _media_cleanup_loop(media: Any, config: Config) -> None:
    while True:
        try:
            await asyncio.to_thread(
                media.cleanup_expired, config.media_retention_days
            )
        except Exception:
            logger.exception("media cleanup failed")
        await asyncio.sleep(6 * 3600)


def _multi_worker(config: Config) -> bool:
    flag = str(os.environ.get("TRAE_MOUTH_MULTI_WORKER", "")).lower()
    if flag in {"1", "true", "yes", "on"}:
        return True
    return int(getattr(config, "workers", 1) or 1) > 1


def create_app(
    config: Optional[Config] = None,
    *,
    transport: Optional[httpx.BaseTransport] = None,
) -> FastAPI:
    config = config or Config.load()
    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if runtime.tune_memory_allocator():
        logger.info("memory allocator tuned: large buffers return to the OS on free")
    multi_worker = _multi_worker(config)

    db = Database(config.db_path)
    db.migrate()
    try:
        native_agent.NativeSessionStore(db).prune(
            int(config.conversation_affinity_ttl or 0)
        )
    except Exception:
        logger.debug("failed to prune native sessions", exc_info=True)
    try:
        # billing_state 每个请求一行，只用于跨请求差分；一周前的行没有价值
        with db.tx() as conn:
            conn.execute(
                "DELETE FROM billing_state WHERE updated_at < ?",
                (int(time.time()) - 7 * 86400,),
            )
    except Exception:
        logger.debug("failed to prune billing state", exc_info=True)
    _apply_persisted_settings(config, db)
    features.load(db)
    fingerprint.load(db)
    responses_routes.bind_db(db)
    secrets = SecretBox(config.master_key)
    accounts = AccountStore(db, secrets, default_concurrency=config.default_concurrency)
    api_keys = ApiKeyStore(db, secrets)
    admin_tokens = AdminTokenStore(db)
    media = MediaService(
        config=config,
        db=db,
        accounts=accounts,
        api_keys=api_keys,
        ensure_device=_ensure_local_device,
        transport=transport,
        fail_stale_on_init=not multi_worker,
    )
    admin = AdminStore(db)
    health_store = ModelHealthStore(db)
    pools = PoolStore(db)
    limiter = LoginLimiter(db=db if multi_worker else None)
    events = EventBus(db if multi_worker else None)
    checkin = checkin_service.CheckinService(
        config=config, db=db, accounts=accounts, pools=pools, transport=transport
    )
    catalog_cache = model_catalog.CatalogCache(
        db, ttl=config.model_catalog_ttl
    )
    refresher = TokenRefresher(
        accounts,
        refresh_window=config.refresh_window,
        interval=config.refresh_interval,
        transport=transport,
        client_id=config.trae_client_id,
        app_version=config.native_app_version,
        ide_version=config.ide_version,
        ide_version_code=config.ide_version_code,
        use_device_info=config.refresh_device_info,
        enabled=config.token_refresh_enabled,
        shared=multi_worker,
    )
    maintenance = maintenance_service.AccountMaintenance(
        config=config,
        db=db,
        accounts=accounts,
        refresher=refresher,
        transport=transport,
        shared=multi_worker,
    )
    coordinator = runtime.Coordinator(db, enabled=multi_worker)

    # 签到结束立刻做一次积分校准：签到奖励和当天的消耗直接反映到余额，
    # 不用等下一个刷新时刻。签到成功的账号优先，没有就全体。
    def _refresh_credits_after_checkin(account_ids: Any = None) -> None:
        try:
            maintenance.start_manual(
                "credits", only=set(account_ids) if account_ids else None
            )
        except Exception:
            logger.debug("credit refresh after check-in failed", exc_info=True)

    checkin.after_pass = _refresh_credits_after_checkin

    http_client: Optional[httpx.AsyncClient] = None
    if transport is None:
        http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=30.0, read=600.0, write=30.0, pool=30.0),
            limits=httpx.Limits(
                max_connections=100, max_keepalive_connections=20
            ),
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        events.bind_loop(asyncio.get_running_loop())
        import_handoff.clear_expired(config)
        if not multi_worker:
            lock_fd = _acquire_instance_lock(config.data_dir / "trae_mouth.lock")
            update_service.reconcile(config, VERSION)
            if config.admin_password and not admin.has_admin():
                try:
                    admin.create_admin(config.admin_username, config.admin_password)
                    logger.info("created initial admin from environment")
                except Exception:
                    logger.exception("failed to bootstrap admin")
            refresher.start()
            update_task = asyncio.create_task(_scheduled_update_check(config))
            auto_checkin_task = asyncio.create_task(_auto_checkin_loop(checkin))
            maintenance_task = asyncio.create_task(_maintenance_loop(maintenance))
            billing_task = asyncio.create_task(_billing_poll_loop(maintenance, config))
            media_cleanup_task = asyncio.create_task(
                _media_cleanup_loop(media, config)
            )
            # 启动流程走到这里说明新版本可以正常工作：确认这次更新并清理旧备份
            try:
                update_service.commit_pending(config, VERSION)
            except Exception:
                logger.debug("failed to commit pending update", exc_info=True)
            try:
                yield
            finally:
                for task in (
                    update_task,
                    auto_checkin_task,
                    maintenance_task,
                    billing_task,
                    media_cleanup_task,
                ):
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                refresher.stop()
                if http_client is not None:
                    await http_client.aclose()
                _release_instance_lock(lock_fd)
            return

        # 多 worker：后台任务只在主 worker（leader）上运行，其余 worker 只处理请求
        last_revision = [db.get_setting("config:__revision")]

        def _sync_runtime() -> None:
            current = db.get_setting("config:__revision")
            if current != last_revision[0]:
                last_revision[0] = current
                _apply_persisted_settings(config, db)
                accounts.default_concurrency = max(
                    1, int(config.default_concurrency or 1)
                )
                refresher.refresh_window = config.refresh_window
                refresher.interval = config.refresh_interval
                refresher.use_device_info = config.refresh_device_info
                refresher.enabled = bool(
                    getattr(config, "token_refresh_enabled", True)
                )
                catalog_cache.ttl = config.model_catalog_ttl
                account_router.cooldown = config.account_cooldown
                account_router.min_credits = config.min_account_credits
                account_router.prefer_expiring = config.prefer_expiring_credits
                account_router.rotation_credit_share = (
                    config.account_rotation_credit_share
                )
            catalog_cache.sync_from_db()
            features.refresh()
            fingerprint.refresh()
            account_router.touch_leases()

        async def _runtime_sync_loop() -> None:
            while True:
                try:
                    await asyncio.to_thread(_sync_runtime)
                except Exception:
                    logger.debug("runtime sync failed", exc_info=True)
                await asyncio.sleep(1.0)

        leader_state: dict[str, Any] = {
            "started": False,
            "tasks": [],
            "prewarm": None,
        }

        def _start_leader_jobs() -> None:
            if leader_state["started"]:
                return
            leader_state["started"] = True
            logger.info("worker %s became leader", os.getpid())
            if config.admin_password and not admin.has_admin():
                try:
                    admin.create_admin(config.admin_username, config.admin_password)
                    logger.info("created initial admin from environment")
                except Exception:
                    logger.exception("failed to bootstrap admin")
            try:
                update_service.reconcile(config, VERSION)
            except Exception:
                logger.debug("failed to reconcile update job", exc_info=True)
            refresher.start()
            leader_state["tasks"] = [
                asyncio.create_task(_scheduled_update_check(config)),
                asyncio.create_task(_auto_checkin_loop(checkin)),
                asyncio.create_task(_maintenance_loop(maintenance)),
                asyncio.create_task(_billing_poll_loop(maintenance, config)),
                asyncio.create_task(_media_cleanup_loop(media, config)),
            ]
            if config.prewarm_catalogs:
                def _prewarm() -> None:
                    # 快照已落库且版本码匹配：直接复用；版本码变更后自动重拉一次
                    if (
                        catalog_cache.get(model_catalog.IDE_SCOPE) is not None
                        and _catalog_version_matches(model_catalog.IDE_SCOPE)
                    ):
                        return
                    try:
                        refresh_catalog()
                    except Exception:
                        logger.warning("catalog prewarm failed", exc_info=True)

                thread = threading.Thread(
                    target=_prewarm, name="catalog-prewarm", daemon=True
                )
                leader_state["prewarm"] = thread
                thread.start()
            # 启动流程走到这里说明新版本可以正常工作：确认这次更新并清理旧备份
            try:
                update_service.commit_pending(config, VERSION)
            except Exception:
                logger.debug("failed to commit pending update", exc_info=True)

        async def _stop_leader_jobs() -> None:
            if not leader_state["started"]:
                return
            leader_state["started"] = False
            tasks = list(leader_state["tasks"])
            leader_state["tasks"] = []
            for task in tasks:
                task.cancel()
            for task in tasks:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            refresher.stop()

        async def _leader_loop() -> None:
            while True:
                try:
                    is_leader = await asyncio.to_thread(coordinator.ensure_leader)
                    if is_leader and not leader_state["started"]:
                        _start_leader_jobs()
                    elif not is_leader and leader_state["started"]:
                        await _stop_leader_jobs()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("leader loop failed")
                await asyncio.sleep(2.0)

        sync_task = asyncio.create_task(_runtime_sync_loop())
        leader_task = asyncio.create_task(_leader_loop())
        try:
            yield
        finally:
            leader_task.cancel()
            try:
                await leader_task
            except asyncio.CancelledError:
                pass
            await _stop_leader_jobs()
            sync_task.cancel()
            try:
                await sync_task
            except asyncio.CancelledError:
                pass
            coordinator.release()
            if http_client is not None:
                await http_client.aclose()

    app = FastAPI(
        title="Trae Mouth",
        version=VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.config = config
    app.state.db = db
    app.state.accounts = accounts
    app.state.admin = admin
    app.state.api_keys = api_keys
    app.state.pools = pools
    app.state.admin_tokens = admin_tokens
    app.state.media = media
    app.state.limiter = limiter
    app.state.refresher = refresher
    app.state.events = events
    app.state.catalog_cache = catalog_cache
    app.state.transport = transport
    app.state.http_client = http_client
    app.state.checkin = checkin
    app.state.maintenance = maintenance
    app.state.coordinator = coordinator
    app.state.boot_id = BOOT_ID
    app.state.started_at = now_ts()
    account_router = AccountRouter(
        accounts,
        affinity_ttl=config.conversation_affinity_ttl,
        cooldown=config.account_cooldown,
        rotation_idle_seconds=config.account_rotation_idle_seconds,
        rotation_credit_share=config.account_rotation_credit_share,
        min_credits=config.min_account_credits,
        prefer_expiring=config.prefer_expiring_credits,
        shared=multi_worker,
    )
    app.state.account_router = account_router

    def _admin_request_ip(request: Request) -> str:
        return client_ip(request, bool(config.trust_proxy))

    def _is_local_request(request: Request) -> bool:
        """本机直连（不含经反代转发的公网请求）。"""
        host = client_ip(request, bool(config.trust_proxy))
        if host in {"localhost", "::1"}:
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    def _admin_session_only(path: str, method: str) -> bool:
        if path.startswith(
            (
                "/admin/api/access-tokens",
                "/admin/api/keys",
                "/admin/api/update",
                "/admin/api/restart",
                "/admin/api/accounts/import",
                "/admin/api/accounts/export",
                "/admin/api/accounts/manual",
                "/admin/api/accounts/register-devices",
                "/admin/api/pools",
            )
        ):
            return True
        if path == "/admin/api/logs/clear":
            return True
        if path == "/admin/api/logs" and method == "DELETE":
            return True
        if path == "/admin/api/password":
            return True
        if path == "/admin/api/settings" and method not in {"GET", "HEAD"}:
            return True
        if path.startswith("/admin/api/admin"):
            return True
        if path.startswith("/admin/api/accounts/") and method == "DELETE":
            return True
        return False

    # -- middleware -----------------------------------------------------
    @app.middleware("http")
    async def security_middleware(request: Request, call_next):
        path = request.url.path
        if path.startswith("/admin/api/"):
            # 默认拒绝：除登录、初始化和初始化状态查询外，未认证一律 401。
            # 不能只靠各接口自己挂 Depends(current_admin)，漏挂一处就等于裸奔。
            public = path in {
                "/admin/api/login",
                "/admin/api/setup",
                "/admin/api/status",
            }
            session_token = request.cookies.get(SESSION_COOKIE, "")
            if not (session_token and admin.get_session(session_token)):
                header = request.headers.get("authorization", "")
                bearer = (
                    header[7:].strip()
                    if header.lower().startswith("bearer ")
                    else ""
                )
                if bearer.startswith(TOKEN_PREFIX):
                    record = admin_tokens.resolve(bearer)
                    if record is None or not admin_tokens.usable(record):
                        return JSONResponse(
                            {"detail": "login required"}, status_code=401
                        )
                    request.state.admin_token_id = record["id"]
                    request.state.admin_token_name = record["name"]
                    request.state.admin_token_scope = record["scope"]
                    admin_tokens.touch(record["id"], _admin_request_ip(request))
                    if record["scope"] != "admin" and request.method not in {
                        "GET",
                        "HEAD",
                        "OPTIONS",
                    }:
                        return JSONResponse(
                            {"detail": "readonly token cannot write"},
                            status_code=403,
                        )
                    if _admin_session_only(path, request.method):
                        return JSONResponse(
                            {"detail": "this endpoint requires an admin session"},
                            status_code=403,
                        )
                elif not public:
                    return JSONResponse(
                        {"detail": "login required"}, status_code=401
                    )
        limit = int(getattr(config, "max_request_bytes", 0) or 0)
        if limit > 0 and request.method in {"POST", "PUT", "PATCH"}:
            raw_length = request.headers.get("content-length", "")
            if raw_length:
                try:
                    if int(raw_length) > limit:
                        return JSONResponse(
                            {"detail": "request body too large"},
                            status_code=413,
                        )
                except ValueError:
                    return JSONResponse(
                        {"detail": "invalid content-length"}, status_code=400
                    )
        if (
            path.startswith("/admin/api/")
            and request.method in {"POST", "PATCH", "DELETE"}
            and path not in {"/admin/api/login", "/admin/api/setup"}
            and getattr(request.state, "admin_token_id", None) is None
        ):
            cookie = request.cookies.get(CSRF_COOKIE, "")
            header = request.headers.get("x-csrf-token", "")
            if not cookie or cookie != header:
                return JSONResponse(
                    {"detail": "CSRF token mismatch"}, status_code=403
                )
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if path.startswith("/admin/assets/"):
            response.headers.setdefault(
                "Cache-Control", "public, max-age=31536000, immutable"
            )
        elif path.startswith("/admin"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    # -- dependencies ---------------------------------------------------
    def current_admin(request: Request) -> str:
        token = request.cookies.get(SESSION_COOKIE, "")
        user_id = admin.get_session(token)
        if user_id:
            return user_id
        if getattr(request.state, "admin_token_id", None) is not None:
            return f"token:{getattr(request.state, 'admin_token_name', '')}"
        raise HTTPException(status_code=401, detail="login required")

    def require_admin_api_token(request: Request) -> dict[str, Any]:
        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        record = admin_tokens.resolve(token)
        if record is None or not admin_tokens.usable(record):
            raise HTTPException(status_code=401, detail="invalid admin token")
        if record["scope"] != "admin":
            raise HTTPException(status_code=403, detail="admin scope required")
        admin_tokens.touch(record["id"], _admin_request_ip(request))
        return record

    # -- pages ----------------------------------------------------------
    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        """下游协议统一用 OpenAI 错误结构，管理端保留 FastAPI 默认结构。"""

        if request.url.path.startswith("/v1/"):
            first = (exc.errors() or [{}])[0]
            location = ".".join(
                str(part) for part in (first.get("loc") or []) if part != "body"
            )
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "message": str(first.get("msg") or "invalid request"),
                        "type": "invalid_request_error",
                        "param": location or None,
                        "code": "invalid_request",
                    }
                },
            )
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(HTTPException)
    async def _http_error(request: Request, exc: HTTPException):
        """下游协议的错误体统一成 OpenAI 结构，管理端沿用默认结构。"""

        if request.url.path.startswith("/v1/"):
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "error": {
                        "message": str(exc.detail),
                        "type": (
                            "invalid_request_error"
                            if exc.status_code < 500
                            else "upstream_error"
                        ),
                        "code": exc.status_code,
                    }
                },
            )
        return await http_exception_handler(request, exc)

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse("/admin", status_code=302)

    @app.get("/healthz", include_in_schema=False)
    def healthz(request: Request) -> Any:
        # 账号数量与版本只给本机巡检，不对外暴露
        if not _is_local_request(request):
            raise HTTPException(status_code=404, detail="not found")
        rows = accounts.list()
        return {
            "ok": True,
            "version": VERSION,
            "accounts": len(rows),
            "active": sum(1 for row in rows if row.status == STATUS_ACTIVE),
            "mode": "IDE / SOLO" if config.global_ide else "自适应",
            "time": now_ts(),
        }

    @app.get("/metrics", include_in_schema=False)
    def metrics(request: Request) -> Any:
        if not _is_local_request(request):
            raise HTTPException(status_code=404, detail="not found")
        rows = accounts.list()
        summary = api_keys.usage_summary(days=1)
        requests = sum(int(row.get("requests") or 0) for row in summary["rows"])
        errors = sum(int(row.get("errors") or 0) for row in summary["rows"])
        total_tokens = sum(
            int(row.get("total_tokens") or 0) for row in summary["rows"]
        )
        lines = [
            "# HELP trae_mouth_accounts Total account count",
            "# TYPE trae_mouth_accounts gauge",
            f"trae_mouth_accounts {len(rows)}",
            "# HELP trae_mouth_active_accounts Active account count",
            "# TYPE trae_mouth_active_accounts gauge",
            f"trae_mouth_active_accounts {sum(1 for row in rows if row.status == STATUS_ACTIVE)}",
            "# HELP trae_mouth_requests_24h Requests in the last 24 hours",
            "# TYPE trae_mouth_requests_24h gauge",
            f"trae_mouth_requests_24h {requests}",
            "# HELP trae_mouth_errors_24h Error requests in the last 24 hours",
            "# TYPE trae_mouth_errors_24h gauge",
            f"trae_mouth_errors_24h {errors}",
            "# HELP trae_mouth_tokens_24h Total tokens in the last 24 hours",
            "# TYPE trae_mouth_tokens_24h gauge",
            f"trae_mouth_tokens_24h {total_tokens}",
        ]
        return Response("\n".join(lines) + "\n", media_type="text/plain")

    # -- admin auth -----------------------------------------------------
    @app.post("/admin/api/setup")
    def setup(body: SetupBody, request: Request, response: Response) -> dict[str, Any]:
        if admin.has_admin():
            raise HTTPException(status_code=409, detail="admin already initialized")
        host = str(getattr(config, "host", "") or "").strip().lower()
        loopback = host in {"127.0.0.1", "::1", "localhost"} or host.startswith("127.")
        if not loopback and not config.admin_password:
            raise HTTPException(
                status_code=403,
                detail="set TRAE_MOUTH_ADMIN_PASSWORD before remote setup",
            )
        username = (body.username or "admin").strip() or "admin"
        try:
            user_id = admin.create_admin(username, body.password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        session = admin.create_session(user_id, config.session_ttl)
        csrf = new_token(24)
        _warn_insecure_cookie(request, config)
        _set_session(response, request, config, session, csrf)
        return {"ok": True, "username": username, "csrf": csrf}

    @app.post("/admin/api/login")
    def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
        key = f"{_admin_request_ip(request)}:{body.username.strip().lower()}"
        if not limiter.allow(key):
            raise HTTPException(status_code=429, detail="too many login attempts")
        user_id = admin.verify(body.username, body.password)
        if not user_id:
            limiter.fail(key)
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        limiter.reset(key)
        admin.audit(user_id, "login", key)
        session = admin.create_session(user_id, config.session_ttl)
        csrf = new_token(24)
        _warn_insecure_cookie(request, config)
        _set_session(response, request, config, session, csrf)
        return {"ok": True, "username": body.username, "csrf": csrf}

    @app.post("/admin/api/logout")
    def logout(
        request: Request,
        response: Response,
        _: str = Depends(current_admin),
    ) -> dict[str, Any]:
        admin.delete_session(request.cookies.get(SESSION_COOKIE, ""))
        _clear_session(response)
        return {"ok": True}

    @app.get("/admin/api/me")
    def me(user_id: str = Depends(current_admin)) -> dict[str, Any]:
        return {"ok": True, "username": admin.username(user_id)}

    @app.post("/admin/api/password")
    def change_password(
        body: PasswordBody,
        user_id: str = Depends(current_admin),
    ) -> dict[str, Any]:
        if not admin.change_password(
            user_id, body.current_password, body.new_password
        ):
            raise HTTPException(status_code=400, detail="当前密码不正确")
        admin.audit(user_id, "password_change", "")
        return {"ok": True}

    def _catalog_version_codes() -> dict[str, str]:
        return {
            "ide_version_code": str(getattr(config, "ide_version_code", "") or ""),
            "solo_version_code": str(getattr(config, "solo_version_code", "") or ""),
            "remote_version_code": str(getattr(config, "remote_version_code", "") or ""),
            "work_version_code": str(getattr(config, "work_version_code", "") or ""),
        }

    def _catalog_version_matches(scope: str) -> bool:
        """快照是否是当前版本码头抓出来的；旧快照缺 version_codes 也算不匹配。"""
        cached = catalog_cache.get(scope)
        if cached is None:
            return True
        return cached.get("version_codes") == _catalog_version_codes()

    def _model_catalog_for(
        account_id: str = "", force: bool = False, *, background: bool = True
    ) -> Optional[dict[str, Any]]:
        """取全局模型目录快照，不请求上游。

        目录已经是全局的一份，与账号无关；``account_id`` 只在没有任何快照时用来
        决定先由谁去拉。刷新统一交给每天 10:00 的轮询任务，这里只读缓存。
        """
        catalog = _merge_snapshots(
            catalog_cache.get(model_catalog.IDE_SCOPE),
            catalog_cache.get(model_catalog.WEB_SCOPE),
        )
        if catalog is not None:
            return catalog
        if force and account_id:
            # 一份快照都没有：用这个账号同步拉一次，避免列表为空
            return refresh_catalog(account_id)
        return None

    def refresh_catalog(
        account_id: str = "", force: bool = False
    ) -> Optional[dict[str, Any]]:
        """用一个账号拉取目录快照并落库。

        IDE 与 Web 分开判断：IDE 每天一次，Web 一周一次。都不需要时直接返回现有快照；
        ``force`` 用于手动刷新，跳过有效期检查。
        """
        need_ide = (
            force
            or not catalog_cache.fresh(model_catalog.IDE_SCOPE)
            or not _catalog_version_matches(model_catalog.IDE_SCOPE)
        )
        need_web = (
            force
            or not catalog_cache.fresh(model_catalog.WEB_SCOPE)
            or not _catalog_version_matches(model_catalog.WEB_SCOPE)
        )
        if not need_ide and not need_web:
            return _model_catalog_for()
        record = accounts.get(account_id) if account_id else None
        if record is None:
            # 没指定账号时按轮询顺序取一个，避免总是同一个人承担拉取
            record = maintenance.catalog_account()
        if record is None:
            return _model_catalog_for()
        secrets = accounts.get_secrets(record.id)
        if (
            secrets.token_expires_at
            and secrets.token_expires_at <= now_ts() + 60
            and secrets.refresh_token
        ):
            refresher.refresh(record.id)
            record = accounts.get(record.id) or record
            secrets = accounts.get_secrets(record.id)
        if not secrets.token:
            raise HTTPException(status_code=400, detail="account has no token")
        device = _ensure_local_device(accounts, record.id, config)
        result = model_catalog.fetch_catalog(
            config,
            secrets.token,
            record.user_id,
            device,
            transport=transport,
            include_web=need_web,
            include_ide=need_ide,
        )
        groups = result.get("groups") or {}
        if need_ide:
            ide_groups = {
                key: group
                for key, group in groups.items()
                if key not in WEB_CATALOG_GROUPS
            }
            if ide_groups:
                catalog_cache.put(
                    model_catalog.IDE_SCOPE,
                    {
                        "groups": ide_groups,
                        "errors": result.get("errors") or {},
                        "fetched_at": result.get("fetched_at"),
                        "version_codes": _catalog_version_codes(),
                        "model_count": sum(
                            int(group.get("model_count") or 0)
                            for group in ide_groups.values()
                            if isinstance(group, dict)
                        ),
                    },
                    record.id,
                )
        if need_web:
            web_groups = {
                key: group
                for key, group in groups.items()
                if key in WEB_CATALOG_GROUPS
            }
            if web_groups:
                catalog_cache.put(
                    model_catalog.WEB_SCOPE,
                    {
                        "groups": web_groups,
                        "errors": result.get("errors") or {},
                        "fetched_at": result.get("fetched_at"),
                        "version_codes": _catalog_version_codes(),
                        "model_count": sum(
                            int(group.get("model_count") or 0)
                            for group in web_groups.values()
                            if isinstance(group, dict)
                        ),
                    },
                    record.id,
                )
        merged = _model_catalog_for()
        if merged is not None:
            merged["ok"] = bool(merged.get("groups"))
            merged["account_id"] = record.id
            merged["account"] = record.to_public()
        return merged

    # 后台任务用它刷新目录快照
    maintenance.catalog_for = refresh_catalog
    maintenance.catalog_cache = catalog_cache

    async def _probe_model_health() -> dict[str, Any]:
        catalog_data = _model_catalog_for("", False)
        return await probe_all(
            config,
            accounts,
            health_store,
            catalog_data,
            global_ide=config.global_ide,
            only=health_store.selected(),
        )

    maintenance.model_health_probe = _probe_model_health

    # -- account reads ---------------------------------------------------
    @app.get("/admin/api/accounts")
    def list_accounts(_: str = Depends(current_admin)) -> dict[str, Any]:
        rows = []
        for record in accounts.list():
            row = record.to_public()
            # 被上游 4031 摘除的模型：账号状态仍是正常，只在列表上打个标记。
            row["detached_models"] = detached_models_for(record.id)
            rows.append(row)
        return {"ok": True, "accounts": rows, "server_time": now_ts()}

    @app.post("/admin/api/accounts/order")
    def reorder_accounts(
        body: AccountOrderBody, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        ordered = accounts.set_order(body.ids)
        admin.audit(user_id, "account_reorder", f"{len(ordered)} accounts")
        return {"ok": True, "order": ordered}

    @app.get("/admin/api/accounts/device-status")
    def list_device_status(_: str = Depends(current_admin)) -> dict[str, Any]:
        """检查账号的模拟设备注册状态，不调用上游、不改数据。"""

        rows: list[dict[str, Any]] = []
        counts = {"registered": 0, "unregistered": 0, "unknown": 0}
        for record in accounts.list():
            device = accounts.get_device(record.id)
            marker = _device_marker(accounts, record.id)
            registered = _device_registered(accounts, record.id)
            status = _device_status(device, marker, registered)
            counts[status] += 1
            rows.append(
                {
                    "account_id": record.id,
                    "label": record.label,
                    "username": record.username,
                    "account_status": record.status,
                    "device_status": status,
                    "device_id": getattr(device, "device_id", ""),
                    "device_name": getattr(device, "device_name", ""),
                    "device_model": getattr(device, "device_model", ""),
                }
            )
        return {
            "ok": True,
            "summary": {"total": len(rows), **counts},
            "accounts": rows,
        }

    @app.post("/admin/api/accounts/register-devices")
    def register_devices(
        body: RegisterDevicesBody, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        """为指定账号（空列表 = 全部账号）重新注册模拟设备。"""

        records = accounts.list()
        by_id = {record.id: record for record in records}
        targets = list(body.account_ids) or [record.id for record in records]
        unknown = [account_id for account_id in targets if account_id not in by_id]
        if unknown:
            raise HTTPException(
                status_code=404, detail=f"account not found: {unknown[0]}"
            )
        results: list[dict[str, Any]] = []
        for account_id in targets:
            record = by_id[account_id]
            device = accounts.get_device(account_id)
            marker = _device_marker(accounts, account_id)
            registered = _device_registered(accounts, account_id)
            before = _device_status(device, marker, registered)
            if before == "registered" and not body.force:
                results.append(
                    {
                        "account_id": account_id,
                        "label": record.label,
                        "username": record.username,
                        "ok": True,
                        "skipped": True,
                        "device_status": "registered",
                        "device_id": getattr(device, "device_id", ""),
                        "error": "",
                    }
                )
                continue
            ok, device, error = _register_account_device(
                accounts, account_id, config, force=True
            )
            results.append(
                {
                    "account_id": account_id,
                    "label": record.label,
                    "username": record.username,
                    "ok": ok,
                    "skipped": False,
                    "device_status": "registered" if ok else "unregistered",
                    "device_id": getattr(device, "device_id", ""),
                    "error": error,
                }
            )
        ok_count = sum(1 for item in results if item["ok"])
        admin.audit(
            user_id, "account_device_register", f"{ok_count}/{len(results)}"
        )
        return {
            "ok": ok_count == len(results),
            "results": results,
            "summary": {
                "total": len(results),
                "ok": ok_count,
                "failed": len(results) - ok_count,
            },
        }

    # -- account pools ----------------------------------------------------
    def _checked_pool(pool_id: str) -> str:
        """账号池必须真实存在；空字符串表示未分组/不限定。"""
        pool_id = str(pool_id or "").strip()
        if pool_id and pools.get(pool_id) is None:
            raise HTTPException(status_code=404, detail="账号池不存在")
        return pool_id

    @app.get("/admin/api/pools")
    def list_pools(_: str = Depends(current_admin)) -> dict[str, Any]:
        account_count: dict[str, int] = {}
        for record in accounts.list():
            if record.pool_id:
                account_count[record.pool_id] = account_count.get(record.pool_id, 0) + 1
        return {
            "ok": True,
            "pools": [
                {
                    **record.to_public(),
                    "account_count": account_count.get(record.id, 0),
                    "key_count": pools.key_usage(record.id),
                }
                for record in pools.list()
            ],
        }

    @app.post("/admin/api/pools")
    def create_pool(
        body: PoolCreateBody, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        try:
            record = pools.create(name=body.name, note=body.note)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        admin.audit(user_id, "pool_create", f"{record.id} {record.name}")
        return {"ok": True, "pool": record.to_public()}

    @app.patch("/admin/api/pools/{pool_id}")
    def patch_pool(
        pool_id: str,
        body: PoolPatchBody,
        user_id: str = Depends(current_admin),
    ) -> dict[str, Any]:
        if pools.get(pool_id) is None:
            raise HTTPException(status_code=404, detail="账号池不存在")
        try:
            record = pools.update(pool_id, body.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        admin.audit(user_id, "pool_update", pool_id)
        return {"ok": True, "pool": record.to_public() if record else None}

    @app.delete("/admin/api/pools/{pool_id}")
    def delete_pool(pool_id: str, user_id: str = Depends(current_admin)) -> dict[str, Any]:
        if pools.get(pool_id) is None:
            raise HTTPException(status_code=404, detail="账号池不存在")
        used = pools.key_usage(pool_id)
        if used:
            # 删了池，这些密钥会悄悄落到全部账号上，两个池就不再互不影响
            raise HTTPException(
                status_code=409,
                detail=f"仍有 {used} 个密钥在使用这个账号池，先给它们换池或改为全部账号",
            )
        moved = accounts.clear_pool(pool_id)
        pools.delete(pool_id)
        admin.audit(user_id, "pool_delete", f"{pool_id} accounts={moved}")
        return {"ok": True, "moved": moved}

    @app.get("/admin/api/events")
    async def account_event_stream(
        request: Request, _: str = Depends(current_admin)
    ) -> StreamingResponse:
        if events.db is not None:
            last_id = await asyncio.to_thread(events.latest_id)

            async def db_generator():
                nonlocal last_id
                yield "retry: 3000\n\n"
                idle = 0.0
                while True:
                    if await request.is_disconnected():
                        break
                    items = await asyncio.to_thread(events.events_after, last_id)
                    if items:
                        idle = 0.0
                        for event_id, payload in items:
                            last_id = max(last_id, event_id)
                            yield "data: " + json.dumps(
                                payload, ensure_ascii=False
                            ) + "\n\n"
                    else:
                        idle += 0.8
                        if idle >= 15.0:
                            idle = 0.0
                            yield ": ping\n\n"
                    await asyncio.sleep(0.8)

            return StreamingResponse(
                db_generator(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        queue = events.subscribe()

        async def generator():
            try:
                yield "retry: 3000\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
            finally:
                events.unsubscribe(queue)

        return StreamingResponse(
            generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/admin/api/accounts/{account_id}")
    def get_account(
        account_id: str, _: str = Depends(current_admin)
    ) -> dict[str, Any]:
        record = accounts.get(account_id)
        if not record:
            raise HTTPException(status_code=404, detail="account not found")
        device = _ensure_local_device(accounts, account_id, config)
        return {
            "ok": True,
            "account": record.to_public(),
            "device": device.to_dict() if device else None,
        }

    @app.get("/admin/api/accounts/{account_id}/models")
    def account_models(
        account_id: str,
        refresh: int = 0,
        _: str = Depends(current_admin),
    ) -> dict[str, Any]:
        if not accounts.get(account_id):
            raise HTTPException(status_code=404, detail="account not found")
        # refresh=1 与 POST /models/refresh 等价：用该账号同步拉一次并更新快照
        catalog = (
            refresh_catalog(account_id)
            if refresh
            else _model_catalog_for(account_id)
        )
        if not isinstance(catalog, dict):
            raise HTTPException(status_code=404, detail="model catalog unavailable")
        public = json.loads(json.dumps(catalog, ensure_ascii=False))
        for group in (public.get("groups") or {}).values():
            if not isinstance(group, dict):
                continue
            for model in group.get("models") or []:
                if isinstance(model, dict):
                    model.pop("raw", None)
        return public

    @app.post("/admin/api/accounts/{account_id}/models/refresh")
    def refresh_account_models(
        account_id: str, _: str = Depends(current_admin)
    ) -> dict[str, Any]:
        # 目录是全局快照：这个入口用指定账号拉一次并更新快照
        if not accounts.get(account_id):
            raise HTTPException(status_code=404, detail="account not found")
        catalog = refresh_catalog(account_id)
        public = json.loads(json.dumps(catalog, ensure_ascii=False))
        for group in (public.get("groups") or {}).values():
            if not isinstance(group, dict):
                continue
            for model in group.get("models") or []:
                if isinstance(model, dict):
                    model.pop("raw", None)
        return public

    @app.get("/admin/api/accounts/{account_id}/events")
    def account_events(
        account_id: str,
        category: str = "",
        before: int = 0,
        limit: int = 50,
        _: str = Depends(current_admin),
    ) -> dict[str, Any]:
        if not accounts.get(account_id):
            raise HTTPException(status_code=404, detail="account not found")
        limit = max(1, min(limit, ACCOUNT_EVENT_LIMIT))
        rows = accounts.events(
            account_id, limit=limit + 1, before=before, category=category
        )
        return {
            "ok": True,
            "events": rows[:limit],
            "counts": accounts.event_counts(account_id),
            "has_more": len(rows) > limit,
        }

    # -- imports ---------------------------------------------------------
    def _publish_account(record, kind: str = "account_changed") -> None:
        events.publish(
            {
                "type": kind,
                "account_id": record.id,
                "user_id": record.user_id,
                "username": record.username,
                "status": record.status,
            }
        )

    def _export_flat_account(record) -> dict[str, Any]:
        """把账号还原成扁平导入 JSON 的单条格式，便于导出后再导入。"""

        secrets = accounts.get_secrets(record.id)
        device = accounts.get_device(record.id)
        private_key = accounts.get_device_private_key(record.id)
        os_name = (
            getattr(device, "os_name", "") or getattr(device, "device_type", "")
            if device
            else ""
        ).strip()
        os_info = "Windows" if "win" in os_name.lower() else os_name
        return {
            "type": "oauth",
            "access": secrets.token,
            "refresh": secrets.refresh_token,
            "expires": (
                int(secrets.token_expires_at) * 1000
                if secrets.token_expires_at
                else None
            ),
            "refreshExpires": (
                int(secrets.refresh_expires_at) * 1000
                if secrets.refresh_expires_at
                else None
            ),
            "accountId": record.username,
            "uid": record.user_id,
            "clientId": record.client_id,
            "deviceId": getattr(device, "device_id", "") if device else "",
            "machineId": getattr(device, "machine_id", "") if device else "",
            "devicePublicKey": getattr(device, "public_key", "") if device else "",
            "devicePrivateKey": private_key,
            "deviceBrand": (
                (getattr(device, "device_model", "") or getattr(device, "brand", ""))
                if device
                else ""
            ),
            "deviceCPU": (
                (
                    getattr(device, "cpu_manufacturer", "")
                    or getattr(device, "cpu", "")
                )
                if device
                else ""
            ),
            "osInfo": os_info,
            "osVersion": (
                (
                    getattr(device, "os_release", "")
                    or getattr(device, "os_version", "")
                )
                if device
                else ""
            ),
            "osVersionName": (
                (
                    getattr(device, "os_version", "")
                    or getattr(device, "os_release", "")
                )
                if device
                else ""
            ),
            "host": record.host,
            "authHost": record.host,
            "loginType": "web_session",
        }

    @app.post("/admin/api/accounts/export")
    def export_accounts(
        body: ExportAccountsBody, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        """导出所选账号为扁平 JSON；可选导出后停用这些账号。"""

        ids = list(
            dict.fromkeys(str(item).strip() for item in body.account_ids if str(item).strip())
        )
        if not ids:
            raise HTTPException(status_code=400, detail="未选择要导出的账号")
        records = {record.id: record for record in accounts.list()}
        unknown = [account_id for account_id in ids if account_id not in records]
        if unknown:
            raise HTTPException(
                status_code=404, detail=f"account not found: {unknown[0]}"
            )
        exported = [_export_flat_account(records[account_id]) for account_id in ids]
        disabled = 0
        if body.disable:
            for account_id in ids:
                accounts.set_status(
                    account_id, STATUS_DISABLED, "disabled by admin", actor="admin"
                )
                updated = accounts.get(account_id)
                if updated:
                    _publish_account(updated)
                disabled += 1
        admin.audit(
            user_id,
            "account_export",
            f"{len(exported)} accounts disable={body.disable}",
        )
        filename = "trae-mouth-accounts-" + time.strftime("%Y%m%d-%H%M%S") + ".json"
        return {
            "ok": True,
            "filename": filename,
            "accounts": exported,
            "exported": len(exported),
            "disabled": disabled,
        }

    def _store_imported(
        imported: ImportedAccount,
        label: str = "",
        pool_id: str = "",
        actor: str = "admin",
        keep_device: bool = False,
        device_mode: str = "simulate",
        replace_device: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        record, created = accounts.add_imported(
            imported,
            label=label,
            actor=actor,
            replace_device=replace_device,
        )
        if (
            keep_device
            and imported.device is not None
            and imported.device.public_key
            and imported.device.private_key_pem
        ):
            # PKCE 授权码换来的令牌绑定在登录时的设备上，换设备会失去原生刷新。
            _set_device_marker(accounts, record.id, device_mode)
            _set_device_registered(accounts, record.id, "1")
        else:
            # 导入后立刻生成并注册模拟设备，避免首次测试仍带未注册设备号。
            try:
                _ensure_device(accounts, record.id, config)
            except Exception:
                logger.debug("ensure device after import failed", exc_info=True)
        if pool_id and pools.get(pool_id) is not None:
            # 池在签发导入码时校验过；校验后又被删掉的极端情况留作未分组
            accounts.set_pool(record.id, pool_id)
            record = accounts.get(record.id) or record
        _publish_account(record, "account_imported" if created else "account_updated")
        return record.to_public(), created

    @app.post("/admin/api/accounts/import/local")
    def import_local(
        body: ImportLocalBody, _: str = Depends(current_admin)
    ) -> dict[str, Any]:
        if not config.allow_local_import:
            raise HTTPException(status_code=403, detail="local import disabled")
        pool_id = _checked_pool(body.pool_id)
        imported: list[tuple[str, ImportedAccount]] = []
        import_kwargs = _import_kwargs(config)
        local_device = _import_device(config)
        if local_device:
            import_kwargs["device"] = local_device
        if body.path:
            expanded = os.path.expandvars(os.path.expanduser(body.path))
            try:
                imported.append(
                    (
                        "cn",
                        importer.import_from_path(expanded, **import_kwargs),
                    )
                )
            except importer.ImportError_ as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        else:
            discovered = importer.discover_local_accounts(**import_kwargs)
            if not discovered:
                raise HTTPException(
                    status_code=404,
                    detail=(
                        "没有找到可导入的 Trae 登录信息。请确认本机已安装并登录 Trae CN，"
                        "或使用“上传 storage.json”。"
                    ),
                )
            imported = [(edition, account) for edition, _path, account in discovered]

        added: list[dict[str, Any]] = []
        created_count = 0
        updated_count = 0
        for _edition, account in imported:
            public, created = _store_imported(account, pool_id=pool_id)
            added.append(public)
            created_count += 1 if created else 0
            updated_count += 0 if created else 1
        return {
            "ok": True,
            "created": created_count,
            "updated": updated_count,
            "accounts": added,
        }

    @app.post("/admin/api/accounts/import/json")
    def import_json(
        body: JsonImportBody, _: str = Depends(current_admin)
    ) -> dict[str, Any]:
        if not body.accounts:
            raise HTTPException(status_code=400, detail="JSON 中没有可导入的账号")
        pool_id = _checked_pool(body.pool_id)
        import_kwargs = _import_kwargs(config)
        added: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        created_count = 0
        updated_count = 0
        for index, item in enumerate(body.accounts, start=1):
            try:
                account, real_device = importer.parse_flat_account(
                    item,
                    app_version=import_kwargs["app_version"],
                    ide_version=import_kwargs["ide_version"],
                    ide_version_code=import_kwargs["ide_version_code"],
                )
            except importer.ImportError_ as exc:
                failed.append({"index": index, "error": str(exc)})
                continue
            try:
                public, created = _store_imported(
                    account,
                    pool_id=pool_id,
                    actor="json_import",
                    keep_device=real_device,
                    device_mode="imported",
                    replace_device=real_device,
                )
            except Exception as exc:  # noqa: BLE001
                failed.append({"index": index, "error": str(exc)[:200]})
                continue
            added.append(public)
            created_count += 1 if created else 0
            updated_count += 0 if created else 1
        return {
            "ok": True,
            "created": created_count,
            "updated": updated_count,
            "failed": failed,
            "accounts": added,
        }

    @app.post("/admin/api/accounts/import/manual")
    def import_manual(
        body: ManualImportBody, _: str = Depends(current_admin)
    ) -> dict[str, Any]:
        token = body.token.strip()
        refresh_token = body.refresh_token.strip()
        user_id = body.user_id.strip()
        client_id = body.client_id.strip() or config.trae_client_id
        host = body.host.strip() or config.trae_auth_host
        token_expires_at = None
        refresh_expires_at = None
        if not token and refresh_token:
            try:
                exchanged = oauth.exchange_refresh_token(
                    refresh_token,
                    client_id=client_id,
                    user_id=user_id,
                    host=host,
                    transport=transport,
                )
            except importer.ImportError_ as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            token = exchanged["token"]
            refresh_token = exchanged["refresh_token"]
            user_id = user_id or exchanged["user_id"]
            token_expires_at = exchanged.get("token_expires_at")
            refresh_expires_at = exchanged.get("refresh_expires_at")
        if not token:
            raise HTTPException(
                status_code=400, detail="token or refresh_token is required"
            )
        user_id = user_id or jwt_user_id(token)
        if not user_id:
            raise HTTPException(
                status_code=400, detail="cannot determine user id from token"
            )
        token_expires_at = token_expires_at or jwt_expiry(token)
        record, created = accounts.add_manual(
            token=token,
            user_id=user_id,
            refresh_token=refresh_token,
            host=host,
            client_id=client_id,
            label=body.label,
            username=body.username,
            token_expires_at=token_expires_at,
            refresh_expires_at=refresh_expires_at,
            device=build_device(
                app_version=config.login_app_version,
                ide_version=config.ide_version,
                ide_version_code=config.ide_version_code,
            ),
            actor="admin",
        )
        # 手动/批量导入也走同一路径：立即生成并注册模拟设备，
        # 否则首次测试仍会带上未注册设备号触发上游 4011。
        try:
            _ensure_device(accounts, record.id, config)
        except Exception:
            logger.debug("ensure device after manual import failed", exc_info=True)
        pool_id = _checked_pool(body.pool_id)
        if pool_id:
            accounts.set_pool(record.id, pool_id)
            record = accounts.get(record.id) or record
        return {
            "ok": True,
            "created": 1 if created else 0,
            "account": record.to_public(),
        }

    @app.post("/admin/api/accounts/import/code")
    def create_code(
        body: CodeBody, request: Request, _: str = Depends(current_admin)
    ) -> dict[str, Any]:
        code, expires_at = accounts.create_import_code(
            created_by="admin",
            ttl=body.ttl if body.ttl is not None else config.import_code_ttl,
            pool_id=_checked_pool(body.pool_id),
        )
        relay = _relay_base(request, config)
        if _is_loopback(request):
            import_handoff.write(config, code, expires_at, relay)
        return {
            "ok": True,
            "code": code,
            "expires_at": expires_at,
            "relay": relay,
            "bundle_url": f"{relay}/public/helper/bundle?code={code}",
            "oneclick_url": f"{relay}/public/helper/oneclick.bat?code={code}",
            "command": f'start_login.bat "{relay}" "{code}"',
        }

    # -- account actions -------------------------------------------------
    @app.post("/admin/api/accounts/{account_id}/refresh")
    def refresh_account(
        account_id: str, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        record = accounts.get(account_id)
        if not record:
            raise HTTPException(status_code=404, detail="account not found")
        result = refresher.refresh(account_id, force=True)
        admin.audit(user_id, "account_refresh", account_id)
        record = accounts.get(account_id)
        if record:
            _publish_account(record)
        return {
            "ok": result.ok,
            "skipped": result.skipped,
            "message": result.message,
            "account": record.to_public() if record else None,
        }

    @app.post("/admin/api/accounts/{account_id}/test")
    def test_account(
        account_id: str, _: str = Depends(current_admin)
    ) -> dict[str, Any]:
        record = accounts.get(account_id)
        if not record:
            raise HTTPException(status_code=404, detail="account not found")
        secrets = accounts.get_secrets(account_id)
        if (
            secrets.token_expires_at
            and secrets.token_expires_at <= now_ts() + 60
            and secrets.refresh_token
        ):
            refresher.refresh(account_id)
            record = accounts.get(account_id) or record
            secrets = accounts.get_secrets(account_id)
        if not secrets.token:
            raise HTTPException(status_code=400, detail="account has no token")
        device = _ensure_local_device(accounts, account_id, config)
        result = catalog.test_account(
            config, secrets.token, record.user_id, device, transport=transport
        )
        if not result.get("ok"):
            accounts.mark_error(account_id, "account test failed")
        latest = accounts.get(account_id) or record
        _publish_account(latest)
        return {
            "ok": True,
            "result": result,
            "account": latest.to_public(),
        }

    @app.post("/admin/api/accounts/{account_id}/disable")
    def disable_account(
        account_id: str, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        if not accounts.get(account_id):
            raise HTTPException(status_code=404, detail="account not found")
        accounts.set_status(account_id, STATUS_DISABLED, "disabled by admin", actor="admin")
        admin.audit(user_id, "account_disable", account_id)
        record = accounts.get(account_id)
        _publish_account(record)
        return {"ok": True, "account": record.to_public()}

    @app.post("/admin/api/accounts/{account_id}/enable")
    def enable_account(
        account_id: str, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        record = accounts.get(account_id)
        if not record:
            raise HTTPException(status_code=404, detail="account not found")
        accounts.set_status(account_id, STATUS_ACTIVE, "", actor="admin")
        admin.audit(user_id, "account_enable", account_id)
        record = accounts.get(account_id)
        _publish_account(record)
        return {"ok": True, "account": record.to_public()}

    @app.patch("/admin/api/accounts/{account_id}")
    def patch_account(
        account_id: str,
        body: PatchAccountBody,
        user_id: str = Depends(current_admin),
    ) -> dict[str, Any]:
        if not accounts.get(account_id):
            raise HTTPException(status_code=404, detail="account not found")
        if body.label is not None:
            accounts.set_label(account_id, body.label.strip())
        if body.note is not None:
            accounts.set_note(account_id, body.note.strip())
        if body.disabled is not None:
            accounts.set_status(
                account_id,
                STATUS_DISABLED if body.disabled else STATUS_ACTIVE,
                "disabled by admin" if body.disabled else "",
                actor="admin",
            )
        if body.concurrency_limit is not None:
            accounts.set_concurrency(account_id, body.concurrency_limit)
        if body.model_requests_enabled is not None:
            accounts.set_model_requests(account_id, body.model_requests_enabled)
        if body.pool_id is not None:
            accounts.set_pool(account_id, _checked_pool(body.pool_id))
        admin.audit(user_id, "account_update", account_id)
        record = accounts.get(account_id)
        _publish_account(record)
        return {"ok": True, "account": record.to_public()}

    @app.delete("/admin/api/accounts/{account_id}")
    def delete_account(
        account_id: str, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        if not accounts.get(account_id):
            raise HTTPException(status_code=404, detail="account not found")
        accounts.delete(account_id, actor="admin")
        admin.audit(user_id, "account_delete", account_id)
        events.publish({"type": "account_deleted", "account_id": account_id})
        return {"ok": True}

    # -- settings --------------------------------------------------------
    @app.get("/admin/api/model-health")
    def model_health_state(_: str = Depends(current_admin)) -> dict[str, Any]:
        return {
            "ok": True,
            "enabled": health_store.enabled(),
            "models": health_store.selected(),
            "checked_at": health_store.checked_at(),
            "items": health_store.items(),
        }

    @app.post("/admin/api/model-health")
    def model_health_toggle(
        body: ModelHealthToggleBody, _: str = Depends(current_admin)
    ) -> dict[str, Any]:
        if body.enabled is not None:
            health_store.set_enabled(bool(body.enabled))
        if body.models is not None:
            health_store.set_selected(body.models)
        return {
            "ok": True,
            "enabled": health_store.enabled(),
            "models": health_store.selected(),
        }

    @app.post("/admin/api/model-health/run")
    async def model_health_run(_: str = Depends(current_admin)) -> dict[str, Any]:
        # start_manual 要在事件循环里起任务，这个接口必须是 async（同步接口跑在线程池里）
        return {"ok": True, "started": maintenance.start_manual("model_health")}

    @app.get("/admin/api/settings")
    def settings(request: Request, _: str = Depends(current_admin)) -> dict[str, Any]:
        payload = {
            "upstream_mode": "ide",
            "upstream_base_url": config.model_gateway,
            "model_gateway": config.model_gateway,
            "web_api_base": config.web_api_base,
            "auth_host": config.trae_auth_host,
            "refresh_window": config.refresh_window,
            "refresh_interval": config.refresh_interval,
            "default_concurrency": config.default_concurrency,
            "account_cooldown": config.account_cooldown,
            "account_failover_limit": config.account_failover_limit,
            "min_account_credits": config.min_account_credits,
            "prefer_expiring_credits": config.prefer_expiring_credits,
            "refresh_device_info": config.refresh_device_info,
            "token_refresh_enabled": config.token_refresh_enabled,
            "session_credit_share": round(
                config.account_rotation_credit_share * 100, 1
            ),
            "native_interval": config.native_interval,
            "native_retries": config.native_retries,
            "first_token_timeout": config.first_token_timeout,
            "billing_window_seconds": config.billing_window_seconds,
            "billing_scan_seconds": config.billing_scan_seconds,
            "model_catalog_ttl": config.model_catalog_ttl,
            "reasoning_as_content": config.reasoning_as_content,
            "strict_tool_args": config.strict_tool_args,
            "native_early_tool_header": config.native_early_tool_header,
            "global_ide": config.global_ide,
            "native_tools": config.native_tools,
            "native_v5": config.native_v5,
            "auto_update": config.auto_update,
            "auto_update_scope": config.auto_update_scope,
            "prewarm_catalogs": config.prewarm_catalogs,
            "fingerprint_clean": config.fingerprint_clean,
            "max_request_bytes": config.max_request_bytes,
            "tool_result_max_chars": config.tool_result_max_chars,
            "history_max_chars": config.history_max_chars,
            "history_max_messages": config.history_max_messages,
            "native_history_ratio": config.native_history_ratio,
            "text_history_ratio": config.text_history_ratio,
            "models_list_ide": config.models_list_ide,
            "models_list_solo": config.models_list_solo,
            "models_list_remote": config.models_list_remote,
            "models_list_work": config.models_list_work,
            "ide_version": config.ide_version,
            "ide_version_code": config.ide_version_code,
            "solo_version_code": config.solo_version_code,
            "remote_version_code": config.remote_version_code,
            "work_version_code": config.work_version_code,
            "allow_local_import": config.allow_local_import,
            "client_id": config.trae_client_id,
            "checkin_auto": config.checkin_auto,
            "checkin_auto_time": config.checkin_auto_time,
            "checkin_ungrouped": config.checkin_ungrouped,
            "account_stagger_seconds": config.account_stagger_seconds,
            "account_jitter_seconds": config.account_jitter_seconds,
            "token_refresh_margin_hours": config.token_refresh_margin_hours,
            "keepalive_time": config.keepalive_time,
            "credit_refresh_times": config.credit_refresh_times,
            "catalog_refresh_time": config.catalog_refresh_time,
            # 以下只读项来自 .env / 代码默认值，管理台仅展示，修改需重启服务
            "host": config.host,
            "port": config.port,
            "workers": config.workers,
            "session_ttl": config.session_ttl,
            "import_code_ttl": config.import_code_ttl,
            "stream_heartbeat": config.stream_heartbeat,
            "conversation_affinity_ttl": config.conversation_affinity_ttl,
            "account_rotation_idle_seconds": config.account_rotation_idle_seconds,
            "account_rotation_credit_share": config.account_rotation_credit_share,
            "native_history_chars": config.native_history_chars,
            "native_history_ttl": config.native_history_ttl,
            "model_health_time": config.model_health_time,
            "image_history_ttl": config.image_history_ttl,
            "media_retention_days": config.media_retention_days,
            "trae_web_origin": config.trae_web_origin,
            "usage_api_host": config.usage_api_host,
            "login_app_version": config.login_app_version,
            "native_app_version": config.native_app_version,
            "public_base_url": config.public_base_url,
            "cookie_secure": config.cookie_secure,
            "trust_proxy": config.trust_proxy,
            "disable_self_update": config.disable_self_update,
            "log_level": config.log_level,
            "admin_username": config.admin_username,
            "admin_password": "***" if config.admin_password else "",
            "api_key": "***" if config.api_key else "",
            "master_key": "***",
            "native_master_key": (
                "***"
                if os.environ.get("TRAE_MOUTH_NATIVE_MASTER_KEY", "").strip()
                else ""
            ),
            "update_repo": update_service._repo(),
            "max_tool_schema_chars": int(
                os.environ.get("TRAE_MOUTH_MAX_TOOL_SCHEMA_CHARS", "48000") or 48000
            ),
            "data_dir": str(config.data_dir),
            "db_path": str(config.db_path),
            "version": VERSION,
        }
        return {
            "ok": True,
            "version": VERSION,
            "relay": _relay_base(request, config),
            "auth_host": config.trae_auth_host,
            "model_gateway": config.model_gateway,
            "web_api_base": config.web_api_base,
            "refresh_window": config.refresh_window,
            "refresh_interval": config.refresh_interval,
            "default_concurrency": config.default_concurrency,
            "allow_local_import": config.allow_local_import,
            "client_id": config.trae_client_id,
            "settings": payload,
            "raw": payload,
        }

    @app.get("/admin/api/update")
    def update_info(
        force: int = 0, fresh: int = 0, _: str = Depends(current_admin)
    ) -> dict[str, Any]:
        if getattr(config, "disable_self_update", False):
            return {
                "ok": True,
                "current": VERSION,
                "latest": "",
                "available": False,
                "error": "",
                "disabled": True,
                "self_update_disabled": True,
            }
        # fresh=1 由页面打开/刷新触发：只要距上次检查超过一分钟就重新问 GitHub
        result = update_service.check_update(
            VERSION,
            force=bool(force),
            max_age=0 if fresh else None,
        )
        # 容器部署由镜像升级，页面据此禁用自更新按钮
        result["self_update_disabled"] = False
        return result

    @app.post("/admin/api/restart")
    def restart_instance(user_id: str = Depends(current_admin)) -> dict[str, Any]:
        if restart_module.in_container():
            raise HTTPException(
                status_code=403, detail="容器内不支持自重启，请重启容器"
            )
        try:
            started = restart_module.request_restart(config, db)
        except Exception as exc:
            raise HTTPException(
                status_code=500, detail=f"重启失败：{str(exc)[:200]}"
            ) from exc
        if not started:
            raise HTTPException(status_code=409, detail="服务正在重启中")
        admin.audit(user_id, "service_restart", "")
        logger.info("service restart requested by %s pid=%s", user_id, os.getpid())
        return {
            "ok": True,
            "restarting": True,
            "boot_id": BOOT_ID,
            "started_at": app.state.started_at,
        }

    @app.post("/admin/api/update/apply")
    def update_apply(_: str = Depends(current_admin)) -> dict[str, Any]:
        if getattr(config, "disable_self_update", False):
            raise HTTPException(
                status_code=403,
                detail="容器部署已关闭自更新，请拉取新镜像重建容器",
            )
        try:
            return update_service.apply_update(config, VERSION)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)[:300]) from exc

    @app.post("/admin/api/update/import")
    async def update_import(
        request: Request, _: str = Depends(current_admin)
    ) -> dict[str, Any]:
        """用本地上传的 zip 更新；服务器连不上 GitHub 时的兜底通道。

        直接收原始字节，不用 multipart，避免多装一个 python-multipart 依赖。
        """

        if getattr(config, "disable_self_update", False):
            raise HTTPException(
                status_code=403,
                detail="容器部署已关闭自更新，请拉取新镜像重建容器",
            )
        limit = update_service.MAX_ZIP_BYTES
        declared = request.headers.get("content-length", "")
        if declared:
            try:
                if int(declared) > limit:
                    raise HTTPException(status_code=413, detail="安装包超过大小上限")
            except ValueError:
                raise HTTPException(status_code=400, detail="content-length invalid")
        upload = await request.body()
        if not upload:
            raise HTTPException(status_code=400, detail="安装包为空")
        if len(upload) > limit:
            raise HTTPException(status_code=413, detail="安装包超过大小上限")
        update_dir = Path(config.data_dir) / "update"
        update_dir.mkdir(parents=True, exist_ok=True)
        temp = update_dir / f"upload-{uuid.uuid4().hex[:12]}.zip"
        temp.write_bytes(upload)
        try:
            return update_service.import_update(config, VERSION, temp)
        except Exception as exc:
            temp.unlink(missing_ok=True)
            raise HTTPException(status_code=500, detail=str(exc)[:300]) from exc

    @app.get("/admin/api/update/status")
    def update_status(_: str = Depends(current_admin)) -> dict[str, Any]:
        return {"ok": True, "version": VERSION, "job": update_service.read_job(config)}

    @app.delete("/admin/api/update")
    def update_ack(_: str = Depends(current_admin)) -> dict[str, Any]:
        update_service.clear_job(config)
        return {"ok": True}

    @app.get("/admin/api/audit")
    def audit_events(
        limit: int = 100, _: str = Depends(current_admin)
    ) -> dict[str, Any]:
        # 负数会被 SQL 的 LIMIT 当成 1，统一夹到 1..500
        return {"ok": True, "events": admin.audit_events(max(1, min(limit, 500)))}

    # -- api keys --------------------------------------------------------
    def _validate_key_constraints(
        name: str,
        allowed_accounts: Optional[list[str]],
        allowed_ips: Optional[str],
    ) -> None:
        """创建/修改 Key 时先校验，避免绑定到不存在的账号或写入无效 IP。"""

        if len(name or "") > 100:
            raise HTTPException(status_code=400, detail="key 名称最多 100 个字符")
        for account_id in allowed_accounts or []:
            if account_id and not accounts.get(str(account_id)):
                raise HTTPException(
                    status_code=400, detail=f"账号不存在: {account_id}"
                )
        for rule in (
            str(allowed_ips or "").replace("\r", ",").replace("\n", ",").split(",")
        ):
            rule = rule.strip()
            if not rule:
                continue
            try:
                if "/" in rule:
                    ipaddress.ip_network(rule, strict=False)
                else:
                    ipaddress.ip_address(rule)
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail=f"无效的 IP 或网段: {rule}"
                ) from exc

    @app.get("/admin/api/keys")
    def list_api_keys(_: str = Depends(current_admin)) -> dict[str, Any]:
        return {
            "ok": True,
            "keys": [record.to_public() for record in api_keys.list()],
        }

    @app.post("/admin/api/keys")
    def create_api_key(
        body: ApiKeyCreateBody, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        _validate_key_constraints(body.name, body.allowed_accounts, body.allowed_ips)
        try:
            record, token = api_keys.create(
                name=body.name,
                note=body.note,
                scopes=body.scopes,
                allowed_ips=body.allowed_ips,
                allowed_accounts=body.allowed_accounts,
                pool_id=_checked_pool(body.pool_id),
                quota_tokens=body.quota_tokens,
                quota_requests=body.quota_requests,
                expires_at=body.expires_at,
                token=body.key,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        admin.audit(user_id, "key_create", f"{record.id} {record.name}")
        return {"ok": True, "key": record.to_public(), "token": token}

    @app.patch("/admin/api/keys/{key_id}")
    def patch_api_key(
        key_id: str,
        body: ApiKeyPatchBody,
        user_id: str = Depends(current_admin),
    ) -> dict[str, Any]:
        fields = body.model_dump(exclude_unset=True)
        if "name" in fields:
            _validate_key_constraints(str(fields["name"]), None, None)
        if "allowed_accounts" in fields:
            _validate_key_constraints("", fields["allowed_accounts"], None)
        if "allowed_ips" in fields:
            _validate_key_constraints("", None, fields["allowed_ips"])
        if "pool_id" in fields:
            fields["pool_id"] = _checked_pool(fields["pool_id"])
        record = api_keys.update(key_id, fields)
        if record is None:
            raise HTTPException(status_code=404, detail="api key not found")
        admin.audit(user_id, "key_update", key_id)
        return {"ok": True, "key": record.to_public()}

    @app.post("/admin/api/keys/{key_id}/reset")
    def reset_api_key(
        key_id: str, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        record = api_keys.reset_usage(key_id)
        if record is None:
            raise HTTPException(status_code=404, detail="api key not found")
        admin.audit(user_id, "key_reset", key_id)
        return {"ok": True, "key": record.to_public()}

    @app.delete("/admin/api/keys/{key_id}")
    def delete_api_key(
        key_id: str, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        if api_keys.get(key_id) is None:
            raise HTTPException(status_code=404, detail="api key not found")
        api_keys.delete(key_id)
        admin.audit(user_id, "key_delete", key_id)
        return {"ok": True}

    # -- admin access tokens / panel compatibility -----------------------
    @app.get("/admin/api/access-tokens")
    def list_access_tokens(_: str = Depends(current_admin)) -> dict[str, Any]:
        return {"ok": True, "items": admin_tokens.list()}

    @app.post("/admin/api/access-tokens")
    def create_access_token(
        body: AccessTokenCreateBody, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="令牌名称不能为空")
        record = admin_tokens.create(
            name=name,
            scope=body.scope,
            expires_at=body.expires_at,
            created_by=user_id,
        )
        admin.audit(user_id, "access_token_create", record["name"])
        return {"ok": True, **record}

    @app.patch("/admin/api/access-tokens/{token_id}")
    def update_access_token(
        token_id: int,
        body: AccessTokenPatchBody,
        user_id: str = Depends(current_admin),
    ) -> dict[str, Any]:
        fields = body.model_dump(exclude_unset=True)
        if "name" in fields and not str(fields["name"] or "").strip():
            raise HTTPException(status_code=400, detail="令牌名称不能为空")
        record = admin_tokens.update(token_id, fields)
        if record is None:
            raise HTTPException(status_code=404, detail="令牌不存在")
        admin.audit(user_id, "access_token_update", str(token_id))
        return {"ok": True, **record}

    @app.delete("/admin/api/access-tokens/{token_id}")
    def delete_access_token(
        token_id: int, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        if not admin_tokens.delete(token_id):
            raise HTTPException(status_code=404, detail="令牌不存在")
        admin.audit(user_id, "access_token_delete", str(token_id))
        return {"ok": True}

    def _panel_id_for(key_id: str) -> int:
        with db.tx() as conn:
            row = conn.execute(
                "SELECT panel_id FROM api_key_panel_ids WHERE key_id = ?",
                (key_id,),
            ).fetchone()
            if row is not None:
                return int(row["panel_id"])
            cursor = conn.execute(
                "INSERT INTO api_key_panel_ids(key_id) VALUES(?)", (key_id,)
            )
            return int(cursor.lastrowid)

    def _key_id_for_panel(panel_id: int) -> str:
        with db.read() as conn:
            row = conn.execute(
                "SELECT key_id FROM api_key_panel_ids WHERE panel_id = ?",
                (int(panel_id),),
            ).fetchone()
        return str(row["key_id"]) if row else ""

    def _drop_panel_id(panel_id: int) -> None:
        with db.tx() as conn:
            conn.execute(
                "DELETE FROM api_key_panel_ids WHERE panel_id = ?",
                (int(panel_id),),
            )

    @app.get("/api/keys")
    def compat_list_keys(
        _: dict[str, Any] = Depends(require_admin_api_token),
    ) -> list[dict[str, Any]]:
        with db.read() as conn:
            rows = conn.execute(
                "SELECT id, name, prefix, disabled, expires_at, created_at, "
                "last_used_at FROM api_keys ORDER BY rowid"
            ).fetchall()
        return [
            {
                "id": _panel_id_for(str(row["id"])),
                "name": str(row["name"]),
                "prefix": str(row["prefix"]),
                "enabled": not bool(row["disabled"]),
                "expires_at": int(row["expires_at"]) if row["expires_at"] else None,
                "created_at": int(row["created_at"]),
                "last_used_at": int(row["last_used_at"])
                if row["last_used_at"]
                else None,
            }
            for row in rows
        ]

    @app.post("/api/keys")
    def compat_create_key(
        body: CompatKeyCreateBody,
        token: dict[str, Any] = Depends(require_admin_api_token),
    ) -> dict[str, Any]:
        name = body.name.strip()[:64]
        if not name:
            raise HTTPException(status_code=400, detail="密钥名称不能为空")
        record, plaintext = api_keys.create(
            name=name,
            note="created by panel token",
            expires_at=body.expires_at,
        )
        admin.audit(f"token:{token['name']}", "key_create", f"{record.id} {record.name}")
        return {
            "id": _panel_id_for(record.id),
            "name": record.name,
            "key": plaintext,
            "prefix": record.prefix,
            "expires_at": record.expires_at,
        }

    @app.patch("/api/keys/{key_id}")
    def compat_update_key(
        key_id: int,
        body: CompatKeyPatchBody,
        token: dict[str, Any] = Depends(require_admin_api_token),
    ) -> dict[str, Any]:
        internal_id = _key_id_for_panel(key_id)
        if not internal_id:
            raise HTTPException(status_code=404, detail="密钥不存在")
        fields = body.model_dump(exclude_unset=True)
        if "enabled" in fields:
            fields["disabled"] = not bool(fields.pop("enabled"))
        updated = api_keys.update(internal_id, fields)
        if updated is None:
            raise HTTPException(status_code=404, detail="密钥不存在")
        admin.audit(f"token:{token['name']}", "key_update", str(key_id))
        return {"id": int(key_id), "name": updated.name, "expires_at": updated.expires_at}

    @app.delete("/api/keys/{key_id}")
    def compat_delete_key(
        key_id: int,
        token: dict[str, Any] = Depends(require_admin_api_token),
    ) -> dict[str, Any]:
        internal_id = _key_id_for_panel(key_id)
        if not internal_id:
            raise HTTPException(status_code=404, detail="密钥不存在")
        if api_keys.get(internal_id) is None:
            _drop_panel_id(key_id)
            raise HTTPException(status_code=404, detail="密钥不存在")
        api_keys.delete(internal_id)
        _drop_panel_id(key_id)
        admin.audit(f"token:{token['name']}", "key_delete", str(key_id))
        return {"ok": True}

    # -- usage -----------------------------------------------------------
    @app.get("/admin/api/usage")
    def usage_summary(
        days: int = 7,
        api_key_id: str = "",
        account_id: str = "",
        model: str = "",
        _: str = Depends(current_admin),
    ) -> dict[str, Any]:
        return {
            "ok": True,
            **api_keys.usage_summary(
                days=days,
                api_key_id=api_key_id,
                account_id=account_id,
                model=model,
            ),
            "keys": [record.to_public() for record in api_keys.list()],
        }

    @app.get("/admin/api/usage/events")
    def usage_events(
        limit: int = 100,
        api_key_id: str = "",
        account_id: str = "",
        model: str = "",
        _: str = Depends(current_admin),
    ) -> dict[str, Any]:
        return {
            "ok": True,
            "events": api_keys.events(
                limit=limit,
                api_key_id=api_key_id,
                account_id=account_id,
                model=model,
            ),
        }

    # -- public helper endpoints ----------------------------------------
    @app.post("/public/accounts/import/check")
    def check_import_code(body: CodeCheckBody) -> dict[str, Any]:
        expires_at = accounts.check_import_code(body.import_code)
        if expires_at is None:
            raise HTTPException(
                status_code=403, detail="导入码无效、已使用或已过期"
            )
        return {"ok": True, "expires_at": expires_at}

    @app.post("/public/helper/register-device")
    def public_register_device(body: PublicRegisterDeviceBody) -> dict[str, Any]:
        if not accounts.validate_import_code(body.import_code):
            raise HTTPException(status_code=403, detail="导入码无效或已过期")
        device = normalize_device(
            body.device or None,
            app_version=config.login_app_version,
            ide_version=config.ide_version,
            ide_version_code=config.ide_version_code,
        )
        ok, error = _register_simulated_device(device)
        if not ok:
            return {"ok": False, "error": error}
        return {"ok": True, "device_id": device.device_id}

    @app.post("/public/accounts/import/oauth")
    def public_import_oauth(body: PublicOAuthBody) -> dict[str, Any]:
        callback = dict(body.callback or {})
        if body.login_trace_id:
            callback.setdefault("login_trace_id", body.login_trace_id)
        trace = callback.get("login_trace_id") or body.login_trace_id
        if trace and body.login_trace_id and trace != body.login_trace_id:
            raise HTTPException(status_code=400, detail="login_trace_id mismatch")
        # 池记在导入码上：用它进来的账号直接进这个池
        pool_id = accounts.import_code_pool(body.import_code)
        if not accounts.consume_import_code(body.import_code):
            raise HTTPException(
                status_code=403, detail="导入码无效、已使用或已过期"
            )
        import_handoff.clear(config, body.import_code)
        try:
            account = oauth.import_from_callback(
                callback,
                device_data=body.device,
                default_client_id=body.client_id or config.trae_client_id,
                default_host=config.trae_auth_host,
                app_version=config.login_app_version,
                ide_version=config.ide_version,
                ide_version_code=config.ide_version_code,
                transport=transport,
            )
        except importer.ImportError_ as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        used_auth_code = bool(
            callback.get("authCodeInfo")
            or callback.get("authcodeinfo")
            or callback.get("authCode")
            or callback.get("code")
        )
        public, created = _store_imported(
            account,
            pool_id=pool_id,
            actor="web_oauth",
            keep_device=used_auth_code,
        )
        return {"ok": True, "created": created, "account": public}

    @app.post("/public/accounts/import/storage")
    def public_import_storage(body: PublicStorageBody) -> dict[str, Any]:
        pool_id = accounts.import_code_pool(body.import_code)
        if not accounts.consume_import_code(body.import_code):
            raise HTTPException(
                status_code=403, detail="导入码无效、已使用或已过期"
            )
        import_handoff.clear(config, body.import_code)
        import_kwargs = _import_kwargs(config)
        local_device = _import_device(config)
        if local_device:
            import_kwargs["device"] = local_device
        try:
            storage = (
                {importer.SERVER_DATA_KEY: body.server_data}
                if body.server_data
                else None
            )
            account = importer.import_from_encrypted_value(
                body.encrypted_value,
                edition=body.edition or "cn",
                source=body.source or "local_storage",
                storage=storage,
                **import_kwargs,
            )
        except importer.ImportError_ as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        public, created = _store_imported(account, pool_id=pool_id, actor="helper")
        return {"ok": True, "created": created, "account": public}

    @app.get("/public/helper/oneclick.bat", include_in_schema=False)
    def helper_oneclick(request: Request, code: str = "") -> Response:
        if not accounts.validate_import_code(code):
            raise HTTPException(status_code=403, detail="导入码无效或已过期")
        helper_path = config.root / "user tool" / "login_helper.py"
        if not helper_path.exists():
            raise HTTPException(status_code=404, detail="helper not packaged")
        relay = _relay_base(request, config)
        content = build_bat(relay, code, helper_path.read_bytes())
        return Response(
            content=content,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": 'attachment; filename="trae-mouth-login.bat"',
                "Cache-Control": "no-store",
            },
        )

    @app.get("/public/helper/bundle", include_in_schema=False)
    def helper_bundle(request: Request, code: str = "") -> Response:
        if not accounts.validate_import_code(code):
            raise HTTPException(status_code=403, detail="导入码无效或已过期")
        relay = _relay_base(request, config)
        helper_path = config.root / "user tool" / "login_helper.py"
        if not helper_path.exists():
            raise HTTPException(status_code=404, detail="helper not packaged")
        bat = f"""@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
set "RELAY={relay}"
set "CODE={code}"
where python >nul 2>nul
if errorlevel 1 goto try_py
python -c "import sys" >nul 2>nul
if errorlevel 1 goto try_py
set "PY=python"
goto run
:try_py
py -3 -c "import sys" >nul 2>nul
if errorlevel 1 (
  echo [x] Python 3 not found. Install Python 3.10+ and enable "Add Python to PATH".
  pause
  exit /b 1
)
set "PY=py -3"
:run
%PY% "%~dp0login_helper.py" --relay "%RELAY%" --code "%CODE%" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo [x] Helper exited with code %RC%
  pause
)
exit /b %RC%
""".replace("\n", "\r\n")
        readme = """Trae Mouth 登录助手

1. 解压到任意目录。
2. 双击 start_login.bat。
3. 浏览器会自动打开 Trae 授权页，使用干净的 Chrome profile（未安装 Chrome 时用系统默认浏览器）。
4. 登录完成后自动回传并关闭浏览器。

注意：
- 导入码 10 分钟内有效，只能使用一次。
- 助手只监听 127.0.0.1，不会暴露局域网端口。
- 如未安装 Python 3.10+，请先安装；安装时勾选 Add Python to PATH。
"""
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("start_login.bat", bat)
            zf.writestr("README.txt", readme)
            zf.write(helper_path, "login_helper.py")
        headers = {
            "Content-Disposition": 'attachment; filename="trae-mouth-login.zip"',
            "Cache-Control": "no-store",
        }
        return Response(
            content=buffer.getvalue(),
            media_type="application/zip",
            headers=headers,
        )

    app.include_router(
        create_openai_router(
            config=config,
            accounts=accounts,
            api_keys=api_keys,
            refresher=refresher,
            transport=transport,
            # 聊天请求只读本地设备档案；未注册设备不在首字路径上同步注册。
            ensure_device=_ensure_local_device,
            model_catalog_for=_model_catalog_for,
            account_router=account_router,
            async_client=http_client,
            media=media,
            version=VERSION,
            started_at=app.state.started_at,
        )
    )
    app.include_router(
        create_admin_console_router(
            config=config,
            db=db,
            accounts=accounts,
            api_keys=api_keys,
            admin=admin,
            refresher=refresher,
            catalog_cache=catalog_cache,
            account_router=account_router,
            model_catalog_for=_model_catalog_for,
            version=VERSION,
            started_at=app.state.started_at,
            transport=transport,
            checkin=checkin,
            maintenance=maintenance,
            media=media,
            pools=pools,
            ensure_device=_ensure_local_device,
            coordinator=coordinator,
            boot_id=BOOT_ID,
        )
    )

    admin_dist = config.root / "admin-web" / "dist"
    admin_index = admin_dist / "index.html"
    if admin_index.exists():
        app.mount(
            "/admin/assets",
            StaticFiles(directory=str(admin_dist / "assets")),
            name="admin-assets",
        )

        @app.get("/admin/logo.svg", include_in_schema=False)
        def admin_logo() -> FileResponse:
            return FileResponse(
                admin_dist / "logo.svg",
                media_type="image/svg+xml",
                headers={"Cache-Control": "public, max-age=86400"},
            )

        def _admin_index() -> FileResponse:
            return FileResponse(
                admin_index,
                media_type="text/html",
                headers={"Cache-Control": "no-store"},
            )

        @app.get("/admin", include_in_schema=False)
        @app.get("/admin/", include_in_schema=False)
        def admin_root() -> FileResponse:
            return _admin_index()

        @app.get("/admin/{path:path}", include_in_schema=False)
        def admin_spa(path: str) -> Any:
            if path.startswith("api/") or path.startswith("assets/"):
                raise HTTPException(status_code=404, detail="not found")
            return _admin_index()

    if config.prewarm_catalogs and not multi_worker:
        def _prewarm_catalogs() -> None:
            # 快照已落库且版本码匹配：直接复用；版本码变更后自动重拉一次
            if (
                catalog_cache.get(model_catalog.IDE_SCOPE) is not None
                and _catalog_version_matches(model_catalog.IDE_SCOPE)
            ):
                return
            try:
                refresh_catalog()
            except Exception:
                logger.warning("catalog prewarm failed", exc_info=True)

        threading.Thread(
            target=_prewarm_catalogs,
            name="catalog-prewarm",
            daemon=True,
        ).start()

    return app
