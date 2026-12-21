from __future__ import annotations

import base64
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path


def _load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    try:
        for raw in path.read_text("utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if key:
                values[key] = value
    except OSError:
        pass
    return values


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name, "1" if default else "0").lower()
    return raw in {"1", "true", "yes", "on"}


def _env_tristate(name: str, default: str = "auto") -> str:
    """auto / true / false 三态开关；1/0 也认，非法值回落到默认。"""

    raw = _env(name, default).lower()
    if raw in {"1", "true", "yes", "on"}:
        return "true"
    if raw in {"0", "false", "no", "off"}:
        return "false"
    if raw in {"auto", ""}:
        return "auto"
    return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


def _decode_key(raw: str) -> bytes:
    raw = raw.strip()
    if not raw:
        raise ValueError("empty master key")
    try:
        if raw.startswith("base64:"):
            return base64.urlsafe_b64decode(raw[7:] + "=" * (-len(raw[7:]) % 4))
        if raw.startswith("hex:"):
            return bytes.fromhex(raw[4:])
        if len(raw) == 64:
            try:
                return bytes.fromhex(raw)
            except ValueError:
                pass
        return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    except Exception as exc:
        raise ValueError("master key must be base64/hex encoded") from exc


def _resolve_path(value: str, base: Path) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else (base / path)


def _load_master_key(data_dir: Path) -> bytes:
    raw = _env("TRAE_MOUTH_MASTER_KEY")
    if raw:
        key = _decode_key(raw)
    else:
        key_file = _resolve_path(
            _env("TRAE_MOUTH_MASTER_KEY_FILE", str(data_dir / "master.key")),
            data_dir,
        )
        if key_file.exists():
            raw_file = key_file.read_text("ascii").strip()
            key = _decode_key(raw_file)
        else:
            key = secrets.token_bytes(32)
            key_file.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(
                    str(key_file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
            except FileExistsError:
                # 多 worker 首次启动时另一个进程刚建好文件：等它写完再读
                raw_file = ""
                for _ in range(50):
                    try:
                        raw_file = key_file.read_text("ascii").strip()
                    except OSError:
                        raw_file = ""
                    if raw_file:
                        break
                    time.sleep(0.05)
                key = _decode_key(raw_file)
            else:
                with os.fdopen(fd, "w", encoding="ascii") as fh:
                    fh.write(base64.urlsafe_b64encode(key).decode("ascii"))
    if len(key) != 32:
        raise ValueError(f"master key must be 32 bytes, got {len(key)}")
    return key


@dataclass
class Config:
    root: Path
    data_dir: Path
    db_path: Path
    master_key: bytes = field(repr=False)

    admin_username: str = "admin"
    admin_password: str = ""
    host: str = "127.0.0.1"
    port: int = 18792
    # 进程数：1 = 单进程（默认，行为不变）；大于 1 时开启多 worker 分担 CPU
    workers: int = 1
    session_ttl: int = 7 * 86400
    import_code_ttl: int = 600
    refresh_window: int = 86400
    # 刷新令牌时先走带设备签名的原生接口，与真实客户端一致
    refresh_device_info: bool = True
    # 全局令牌续期开关：关闭后任何账号都不再自动换新令牌，
    # 适合同一账号还在本地 Trae 等处登录时避免互相顶掉
    token_refresh_enabled: bool = True
    refresh_interval: int = 300
    default_concurrency: int = 3
    # 目录快照的有效期：每天刷新一次，所以按 24 小时算
    model_catalog_ttl: int = 86400
    api_key: str = ""
    reasoning_as_content: bool = True
    strict_tool_args: bool = True
    # 单条工具结果与整段历史的字符上限。历史预算只作为「模型目录没给上下文」
    # 时的兜底，真正的硬顶是上下文窗口（max_prompt_tokens）。预算压低会让裁剪
    # 提前触发、前缀缓存频繁断开，单轮成本反而成倍上升。
    tool_result_max_chars: int = 30000
    # 0 = 只按模型上下文自动计算；显式设置时作为硬顶（旧默认 1200000 已迁移到 0）
    history_max_chars: int = 0
    history_max_messages: int = 0
    global_ide: bool = True
    # /v1/models 是否返回对应通道的模型；只影响列表，不影响解析。
    # 模型 id 统一带通道前缀（ide- / solo-），关闭后仍可按前缀调用。
    models_list_ide: bool = True
    models_list_solo: bool = True
    # web 通道默认不进 /v1/models：只在关闭 web 通道（global_ide=False）后由用户按需开启
    models_list_remote: bool = False
    models_list_work: bool = False
    # 原生工具通道默认开启；原生不可用时自动回退提示词桥接
    native_tools: bool = True
    # 原生 V5 协议（/api/agent/v5/generate）：独立开关，默认关闭；
    # 开启后工具优先走 V5 增量通道，约 900k token 内支持原生工具与续接，
    # 更高上下文或不可用时回退 V3。
    native_v5: bool = False
    # V5：把大字符串工具参数（Write 的 content、Bash 的 command 等）边收边
    # 下发给客户端，其余字段收齐后按 schema 规范化再补齐；关闭后退回一次性下发。
    native_v5_stream_args: bool = True
    # V5：工具结果和新的用户消息一起到达时（例如客户端中途插入的进度提醒），
    # 在原上下文里续接并把消息一并带上，不再放弃上下文整段重放。
    native_v5_followup_continue: bool = True
    # V5：不得不新建上下文时（切换模型、换账号等），把已有会话的历史按结构
    # 带进新上下文，而不是把整段对话压成文字重放。
    native_v5_carry_history: bool = True
    # V5：每个请求都带 after_compaction=true。上游把它当作「已经压缩过」，不再
    # 要求压缩；否则上下文超过约一半窗口时上游会要求压缩，整段历史被摘要取代。
    # 上游仍要求压缩时不执行压缩，带标记重试，再不行回退 V3。关闭后恢复自动压缩。
    native_v5_skip_compaction: bool = True
    # 原生 agent 通道单账号的最小发起间隔。默认不等待：真实客户端没有这个
    # 间隔，实测约 2900 次原生请求从未触发上游 4011 突发限流；真撞上了由
    # native_retries 重试兜底，而不是让所有请求提前排队。需要保守时可调大。
    native_interval: float = 0.0
    # 原生通道瞬时失败（连接错误、5xx、4011）的重试次数；0 表示不重试。
    # 只重试还没向下游产出任何内容的那一段，避免重复生成。
    native_retries: int = 3
    # 原生通道参数生成期间是否先下发调用头（工具名 + 空参数）。默认关闭：
    # 参数要等整轮结束才整段补发，提前发的头会让客户端拿着空参数去执行
    # 工具；原生工具不支持增量，调用闭环（参数收齐）后才一次性下发。
    native_early_tool_header: bool = False
    # 历史预算占模型输入上限（prompt_max_tokens，缺失时退回 max_context）
    # 的比例。0 = 不主动裁剪，交给上游决定。
    native_history_ratio: float = 1.0
    text_history_ratio: float = 0.875
    # 原生历史字符硬顶。0 = 按上面的比例自动计算；显式设置时取更小的那个。
    native_history_chars: int = 0
    # 原生任务状态（待回灌的工具调用）闲置上限（秒）：超过后不再续接 commit，
    # 按新任务整段重放。0 表示不做时间限制。
    native_history_ttl: int = 24 * 3600
    first_token_timeout: int = 60
    # 账单结算窗口：原生轮询与文本补查的总等待秒数，超过仍无账单就按估算落账
    billing_window_seconds: int = 60
    # 轮询间隔：每隔多久查询一次上游是否有真实账单（也是兜底估算扫描间隔）
    billing_scan_seconds: int = 5
    stream_heartbeat: int = 15
    conversation_affinity_ttl: int = 7 * 86400
    account_failover_limit: int = 2
    account_cooldown: int = 120
    # 选号策略：余额低于闸值的账号不接新请求（0 表示不限制）；
    # 临期优先让新对话先消耗 14 天内会过期的积分
    min_account_credits: float = 100.0
    prefer_expiring_credits: bool = True
    # 对话粘性轮转：空闲超过这么久、或本对话消耗已占该账号两成，
    # 就允许换号。实测缓存能活 9 小时以上，所以空闲阈值给得很宽。
    account_rotation_idle_seconds: int = 1800
    account_rotation_credit_share: float = 0.2
    # 目录快照已经落库，重启不需要重新拉；只在完全没有快照时后台补一次
    prewarm_catalogs: bool = True
    # 请求指纹清洗：转发前把系统提示和工具描述里的第三方客户端名称改成中性说法。
    # 默认关闭，由管理员在设置页按需开启
    fingerprint_clean: bool = False
    max_request_bytes: int = 64 * 1024 * 1024
    # 容器部署时关闭自更新：替换的是容器层，重启即丢，应改用镜像升级
    disable_self_update: bool = False
    # 自动更新：开启后，后台每小时检查一次 GitHub Release，发现允许范围内的新版本
    # 就自动下载安装并重启（等到没有请求在处理时才做）。管理后台可以改并保存。
    auto_update: bool = False
    # 自动更新允许的范围：patch 只升补丁版本，minor 升补丁和小版本
    auto_update_scope: str = "patch"
    # 每日自动签到：开关与当天的发起时刻（HH:MM）
    checkin_auto: bool = False
    checkin_auto_time: str = "09:00"
    # 未分组账号是否参与每日自动签到；各账号池的开关存在 account_pools 里
    checkin_ungrouped: bool = True
    # 账号维护：账号之间的间隔与抖动，令牌刷新提前量，以及保活、积分刷新的时刻
    account_stagger_seconds: int = 10
    account_jitter_seconds: int = 60
    token_refresh_margin_hours: int = 24
    keepalive_time: str = "10:30"
    credit_refresh_times: str = "08:30,14:30,20:30"
    # 模型目录每天刷一次，轮询用一个账号拉取
    catalog_refresh_time: str = "10:00"
    # 拥堵探针：开启后每天这个时刻对目录里的全部模型各发一个极小请求
    model_health_time: str = "09:00"
    # 历史图片引用有效期；超过后视为新会话，避免旧图被新对话继承
    image_history_ttl: int = 12 * 3600
    # 生成结果保留天数；0 表示永久保留，除非手动删除
    media_retention_days: int = 0

    trae_auth_host: str = "https://api.trae.cn"
    trae_client_id: str = "ono9krqynydwx5"
    trae_web_origin: str = "https://solo.trae.cn"
    model_gateway: str = "https://trae-api-cn.mchost.guru"
    web_api_base: str = "https://trae-api-cn.mchost.guru/api/remote/v1"
    # 用量账单接口独立域名：流式事件不报缓存命中，只能从这里回查
    usage_api_host: str = "https://api5-normal.mchost.guru"
    login_app_version: str = "3.4.38"
    native_app_version: str = "3.4.38"
    ide_version: str = "3.4.38"
    # 版本码按通道分开：上游把 VersionCode 当模型配置的分区键，
    # chat_v3 与 solo_agent 各一套，填成别的通道的值就是
    # 4001 config item is empty。web 通道没有版本码，填 0 表示不发。
    # 20261118 的 solo_agent 分区缺少 deepseek-v4.1-flash-1214；
    # 20261216 的目录包含 1214 与现有 1M 变体，IDE / solo 默认锁 20261216。
    ide_version_code: str = "20261216"
    solo_version_code: str = "20261216"
    remote_version_code: str = "0"
    work_version_code: str = "0"

    public_base_url: str = ""
    # auto：按请求协议决定（反代需可信对端透传 X-Forwarded-Proto）；
    # true/false：强制开关。同一进程可能同时被内网 http 和公网 https 访问，
    # 所以默认按请求判断，而不是全局定死。
    cookie_secure: str = "auto"
    allow_local_import: bool = True
    trust_proxy: bool = False
    log_level: str = "INFO"

    @classmethod
    def load(cls, root: str | Path | None = None) -> "Config":
        base = Path(root or Path(__file__).resolve().parent.parent).resolve()
        env_values = _load_env_file(base / ".env")
        # .env only fills variables that are not already exported.
        for key, value in env_values.items():
            os.environ.setdefault(key, value)

        data_dir = _resolve_path(
            _env("TRAE_MOUTH_DATA_DIR", str(base / "data")), base
        )
        data_dir.mkdir(parents=True, exist_ok=True)

        return cls(
            root=base,
            data_dir=data_dir,
            db_path=_resolve_path(
                _env("TRAE_MOUTH_DB_PATH", str(data_dir / "trae_mouth.db")),
                data_dir,
            ),
            master_key=_load_master_key(data_dir),
            admin_username=_env("TRAE_MOUTH_ADMIN_USERNAME", "admin"),
            admin_password=_env("TRAE_MOUTH_ADMIN_PASSWORD"),
            host=_env("TRAE_MOUTH_HOST", "127.0.0.1"),
            port=_env_int("TRAE_MOUTH_PORT", 18792),
            workers=max(1, _env_int("TRAE_MOUTH_WORKERS", 1)),
            session_ttl=_env_int("TRAE_MOUTH_SESSION_TTL", 7 * 86400),
            import_code_ttl=_env_int("TRAE_MOUTH_IMPORT_CODE_TTL", 600),
            refresh_window=_env_int("TRAE_MOUTH_REFRESH_WINDOW", 86400),
            refresh_device_info=_env_bool("TRAE_REFRESH_DEVICE_INFO", True),
            refresh_interval=_env_int("TRAE_MOUTH_REFRESH_INTERVAL", 300),
            default_concurrency=_env_int("TRAE_MOUTH_DEFAULT_CONCURRENCY", 3),
            model_catalog_ttl=_env_int("TRAE_MOUTH_MODEL_CATALOG_TTL", 86400),
            api_key=_env("TRAE_MOUTH_API_KEY"),
            reasoning_as_content=_env_bool("TRAE_MOUTH_REASONING_AS_CONTENT", True),
            strict_tool_args=_env_bool("TRAE_MOUTH_STRICT_TOOL_ARGS", True),
            tool_result_max_chars=_env_int(
                "TRAE_MOUTH_TOOL_RESULT_MAX_CHARS", 30000
            ),
            history_max_chars=_env_int("TRAE_MOUTH_HISTORY_MAX_CHARS", 0),
            history_max_messages=_env_int("TRAE_MOUTH_HISTORY_MAX_MESSAGES", 0),
            global_ide=_env_bool("TRAE_MOUTH_GLOBAL_IDE", True),
            models_list_ide=_env_bool("TRAE_MOUTH_MODELS_IDE", True),
            models_list_solo=_env_bool("TRAE_MOUTH_MODELS_SOLO", True),
            models_list_remote=_env_bool("TRAE_MOUTH_MODELS_REMOTE", False),
            models_list_work=_env_bool("TRAE_MOUTH_MODELS_WORK", False),
            native_tools=_env_bool("TRAE_MOUTH_NATIVE_TOOLS", True),
            native_v5=_env_bool("TRAE_MOUTH_NATIVE_V5", False),
            native_v5_stream_args=_env_bool(
                "TRAE_MOUTH_NATIVE_V5_STREAM_ARGS", True
            ),
            native_v5_followup_continue=_env_bool(
                "TRAE_MOUTH_NATIVE_V5_FOLLOWUP_CONTINUE", True
            ),
            native_v5_carry_history=_env_bool(
                "TRAE_MOUTH_NATIVE_V5_CARRY_HISTORY", True
            ),
            native_v5_skip_compaction=_env_bool(
                "TRAE_MOUTH_NATIVE_V5_SKIP_COMPACTION", True
            ),
            native_interval=_env_float("TRAE_MOUTH_NATIVE_INTERVAL", 0.0),
            native_retries=_env_int("TRAE_MOUTH_NATIVE_RETRIES", 3),
            native_early_tool_header=_env_bool(
                "TRAE_MOUTH_NATIVE_EARLY_TOOL_HEADER", False
            ),
            native_history_chars=_env_int(
                "TRAE_MOUTH_NATIVE_HISTORY_CHARS", 0
            ),
            native_history_ratio=_env_float(
                "TRAE_MOUTH_NATIVE_HISTORY_RATIO", 1.0
            ),
            text_history_ratio=_env_float(
                "TRAE_MOUTH_TEXT_HISTORY_RATIO", 0.875
            ),
            native_history_ttl=_env_int(
                "TRAE_MOUTH_NATIVE_HISTORY_TTL", 24 * 3600
            ),
            first_token_timeout=_env_int("TRAE_MOUTH_FIRST_TOKEN_TIMEOUT", 60),
            billing_window_seconds=_env_int("TRAE_MOUTH_BILLING_WINDOW", 60),
            billing_scan_seconds=_env_int("TRAE_MOUTH_BILLING_SCAN", 5),
            stream_heartbeat=_env_int("TRAE_MOUTH_STREAM_HEARTBEAT", 15),
            conversation_affinity_ttl=_env_int(
                "TRAE_MOUTH_CONVERSATION_AFFINITY_TTL", 7 * 86400
            ),
            account_failover_limit=_env_int(
                "TRAE_MOUTH_ACCOUNT_FAILOVER_LIMIT", 2
            ),
            account_cooldown=_env_int("TRAE_MOUTH_ACCOUNT_COOLDOWN", 120),
            min_account_credits=_env_float(
                "TRAE_MOUTH_MIN_ACCOUNT_CREDITS", 100.0
            ),
            prefer_expiring_credits=_env_bool(
                "TRAE_MOUTH_PREFER_EXPIRING_CREDITS", True
            ),
            account_rotation_idle_seconds=_env_int(
                "TRAE_MOUTH_ROTATION_IDLE_SECONDS", 1800
            ),
            account_rotation_credit_share=_env_float(
                "TRAE_MOUTH_ROTATION_CREDIT_SHARE", 0.2
            ),
            prewarm_catalogs=_env_bool("TRAE_MOUTH_PREWARM_CATALOGS", True),
            fingerprint_clean=_env_bool("TRAE_MOUTH_FINGERPRINT_CLEAN", False),
            disable_self_update=_env_bool(
                "TRAE_MOUTH_DISABLE_SELF_UPDATE", False
            ),
            auto_update=_env_bool("TRAE_MOUTH_AUTO_UPDATE", False),
            auto_update_scope=_env("TRAE_MOUTH_AUTO_UPDATE_SCOPE", "patch"),
            max_request_bytes=_env_int(
                "TRAE_MOUTH_MAX_REQUEST_BYTES", 64 * 1024 * 1024
            ),
            trae_auth_host=_env("TRAE_AUTH_HOST", "https://api.trae.cn"),
            trae_client_id=_env("TRAE_CLIENT_ID", "ono9krqynydwx5"),
            trae_web_origin=_env("TRAE_WEB_ORIGIN", "https://solo.trae.cn"),
            model_gateway=_env(
                "TRAE_MODEL_GATEWAY", "https://trae-api-cn.mchost.guru"
            ),
            web_api_base=_env(
                "TRAE_WEB_API_BASE",
                "https://trae-api-cn.mchost.guru/api/remote/v1",
            ),
            usage_api_host=_env(
                "TRAE_USAGE_API_HOST", "https://api5-normal.mchost.guru"
            ),
            login_app_version=_env("TRAE_LOGIN_APP_VERSION", "3.4.38"),
            native_app_version=_env("TRAE_NATIVE_APP_VERSION", "3.4.38"),
            ide_version=_env("TRAE_IDE_VERSION", "3.4.38"),
            ide_version_code=_env("TRAE_IDE_VERSION_CODE", "20261216"),
            solo_version_code=_env("TRAE_SOLO_VERSION_CODE", "20261216"),
            remote_version_code=_env("TRAE_REMOTE_VERSION_CODE", "0"),
            work_version_code=_env("TRAE_WORK_VERSION_CODE", "0"),
            public_base_url=_env("TRAE_MOUTH_PUBLIC_BASE_URL").rstrip("/"),
            cookie_secure=_env_tristate("TRAE_MOUTH_COOKIE_SECURE", "auto"),
            image_history_ttl=_env_int(
                "TRAE_MOUTH_IMAGE_HISTORY_TTL", 12 * 3600
            ),
            media_retention_days=max(
                0, _env_int("TRAE_MOUTH_MEDIA_RETENTION_DAYS", 0)
            ),
            allow_local_import=_env_bool("TRAE_MOUTH_ALLOW_LOCAL_IMPORT", True),
            trust_proxy=_env_bool("TRAE_MOUTH_TRUST_PROXY", False),
            log_level=_env("TRAE_MOUTH_LOG_LEVEL", "INFO").upper(),
        )
