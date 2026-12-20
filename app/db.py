from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS model_health (
    model TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    first_token_ms INTEGER,
    queue_position INTEGER,
    error TEXT NOT NULL DEFAULT '',
    checked_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS conversation_images (
    conversation_key TEXT NOT NULL,
    seq INTEGER NOT NULL,
    image_id TEXT NOT NULL,
    media_type TEXT NOT NULL DEFAULT 'image/png',
    created_at INTEGER NOT NULL,
    PRIMARY KEY (conversation_key, seq)
);

CREATE TABLE IF NOT EXISTS admin_users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS admin_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS admin_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL DEFAULT '',
    username TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    username TEXT NOT NULL DEFAULT '',
    avatar_url TEXT NOT NULL DEFAULT '',
    edition TEXT NOT NULL DEFAULT 'cn',
    host TEXT NOT NULL DEFAULT 'https://api.trae.cn',
    client_id TEXT NOT NULL DEFAULT '',
    plan TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    status_reason TEXT NOT NULL DEFAULT '',
    cooldown_until INTEGER,
    concurrency_limit INTEGER NOT NULL DEFAULT 2,
    last_used_at INTEGER,
    last_refreshed_at INTEGER,
    last_error TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS account_secrets (
    account_id TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
    token_enc TEXT NOT NULL,
    refresh_token_enc TEXT NOT NULL DEFAULT '',
    token_expires_at INTEGER,
    refresh_expires_at INTEGER,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS account_devices (
    account_id TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
    machine_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    brand TEXT NOT NULL,
    cpu TEXT NOT NULL,
    device_type TEXT NOT NULL,
    os_version TEXT NOT NULL,
    app_version TEXT NOT NULL,
    ide_version TEXT NOT NULL,
    ide_version_code TEXT NOT NULL,
    web_id TEXT NOT NULL DEFAULT '',
    device_name TEXT NOT NULL DEFAULT '',
    device_model TEXT NOT NULL DEFAULT '',
    device_manufacturer TEXT NOT NULL DEFAULT '',
    cpu_manufacturer TEXT NOT NULL DEFAULT '',
    cpu_brand TEXT NOT NULL DEFAULT '',
    cpu_model TEXT NOT NULL DEFAULT '',
    cpu_family TEXT NOT NULL DEFAULT '',
    cpu_stepping TEXT NOT NULL DEFAULT '',
    cpu_speed REAL NOT NULL DEFAULT 0,
    cpu_count INTEGER NOT NULL DEFAULT 0,
    memory INTEGER NOT NULL DEFAULT 0,
    os_name TEXT NOT NULL DEFAULT '',
    os_release TEXT NOT NULL DEFAULT '',
    os_kernel TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL DEFAULT '',
    platform_code TEXT NOT NULL DEFAULT '',
    device_class TEXT NOT NULL DEFAULT '',
    screen_width INTEGER NOT NULL DEFAULT 0,
    screen_height INTEGER NOT NULL DEFAULT 0,
    language TEXT NOT NULL DEFAULT '',
    public_key TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS account_device_keys (
    account_id TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
    private_key_enc TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS account_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT,
    event TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS import_codes (
    code_hash TEXT PRIMARY KEY,
    created_by TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    used_at INTEGER
);

-- 账号池：一组账号的命名分组。密钥选定池后只在该池的账号里选号。
CREATE TABLE IF NOT EXISTS account_pools (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS conversation_accounts (
    conversation_key TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    key_hash TEXT NOT NULL UNIQUE,
    prefix TEXT NOT NULL DEFAULT '',
    scopes TEXT NOT NULL DEFAULT 'chat,models',
    allowed_ips TEXT NOT NULL DEFAULT '',
    quota_tokens INTEGER NOT NULL DEFAULT 0,
    quota_requests INTEGER NOT NULL DEFAULT 0,
    used_tokens INTEGER NOT NULL DEFAULT 0,
    used_requests INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    last_used_at INTEGER,
    expires_at INTEGER,
    disabled INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS usage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL,
    api_key_id TEXT NOT NULL DEFAULT '',
    account_id TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    endpoint TEXT NOT NULL DEFAULT '',
    status INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    first_token_ms INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    source_ip TEXT NOT NULL DEFAULT '',
    client TEXT NOT NULL DEFAULT '',
    reasoning_effort TEXT NOT NULL DEFAULT '',
    context_window INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_accounts_status ON accounts(status);
CREATE INDEX IF NOT EXISTS idx_events_account ON account_events(account_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_expiry ON admin_sessions(expires_at);
CREATE INDEX IF NOT EXISTS idx_import_codes_expiry ON import_codes(expires_at);
CREATE INDEX IF NOT EXISTS idx_conversation_accounts_updated
    ON conversation_accounts(updated_at);
CREATE INDEX IF NOT EXISTS idx_usage_created ON usage_events(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_usage_key ON usage_events(api_key_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_usage_account ON usage_events(account_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_usage_model ON usage_events(model, created_at DESC);

-- 每日用量汇总：调用日志只保留最近 10000 条，趋势和收支不能依赖它，
-- 否则高频使用一天就会把前几天甚至当天早上的数据挤掉。
CREATE TABLE IF NOT EXISTS usage_daily (
    day TEXT PRIMARY KEY,
    requests INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    credits REAL NOT NULL DEFAULT 0,
    billed_cached INTEGER NOT NULL DEFAULT 0,
    billed_prompt INTEGER NOT NULL DEFAULT 0,
    billed_count INTEGER NOT NULL DEFAULT 0,
    first_token_total INTEGER NOT NULL DEFAULT 0,
    first_token_count INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS credit_daily (
    account_id TEXT NOT NULL,
    day TEXT NOT NULL,
    baseline REAL NOT NULL,
    latest REAL NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY(account_id, day)
);

CREATE TABLE IF NOT EXISTS credit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    amount REAL NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS credit_balance (
    account_id TEXT PRIMARY KEY,
    balance REAL NOT NULL,
    updated_at INTEGER NOT NULL
);

-- 权益包明细：刷新积分时按上游返回整体替换。
-- 到期时间来自 expire_time，剩余额度 = credits_limit - credits_amount，
-- 用来提示近期会过期作废的积分。
CREATE TABLE IF NOT EXISTS credit_packs (
    account_id TEXT NOT NULL,
    pack_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    remaining REAL NOT NULL DEFAULT 0,
    expire_at INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY(account_id, pack_id)
);
CREATE INDEX IF NOT EXISTS idx_credit_packs_expire
    ON credit_packs(account_id, expire_at);

CREATE TABLE IF NOT EXISTS model_catalog_snapshot (
    scope TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    fetched_at INTEGER NOT NULL,
    account_id TEXT NOT NULL DEFAULT ''
);

-- 原生 agent 通道的工具轮次状态：下游回灌工具结果时按这张表续接。
-- 主键带 conversation_id：同一个 conversation_key 下可能存在多条并行分支
-- （分叉会话、并行子代理），各自的上游会话必须分别保存，不能互相覆盖。
CREATE TABLE IF NOT EXISTS native_sessions (
    conversation_key TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    agent_run_id TEXT NOT NULL DEFAULT '',
    account_id TEXT NOT NULL DEFAULT '',
    request_seq INTEGER NOT NULL DEFAULT 1,
    pending TEXT NOT NULL DEFAULT '[]',
    updated_at INTEGER NOT NULL,
    protocol TEXT NOT NULL DEFAULT 'v3',
    context_id TEXT NOT NULL DEFAULT '',
    user_message_id TEXT NOT NULL DEFAULT '',
    history_ids TEXT NOT NULL DEFAULT '[]',
    histories TEXT NOT NULL DEFAULT '[]',
    auto_results TEXT NOT NULL DEFAULT '[]',
    after_compaction INTEGER NOT NULL DEFAULT 0,
    -- 会话族：同一段对话换个模型后会话键会变，族号不变，用来找到旧模型的会话
    family TEXT NOT NULL DEFAULT '',
    -- 这条会话属于哪个模型；模型不同的旧上下文不能续接
    model TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (conversation_key, conversation_id)
);

-- 账单接口按会话累计返回，这里记住上一次的累计值，用来算每次请求的增量
CREATE TABLE IF NOT EXISTS billing_state (
    session_id TEXT PRIMARY KEY,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    credits REAL NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);

-- Responses API 的续轮历史：只存每轮增量，previous_response_id 沿 previous_id 还原
CREATE TABLE IF NOT EXISTS response_history (
    response_id TEXT PRIMARY KEY,
    previous_id TEXT NOT NULL DEFAULT '',
    messages TEXT NOT NULL DEFAULT '[]',
    assistant TEXT NOT NULL DEFAULT '{}',
    response TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL,
    api_key_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_response_history_created
    ON response_history(created_at DESC);

-- 图片/视频生成历史：文件默认留在 data/media，只有手动删除才清理
CREATE TABLE IF NOT EXISTS media_jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    prompt TEXT NOT NULL,
    params TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued',
    progress TEXT NOT NULL DEFAULT '',
    file_path TEXT NOT NULL DEFAULT '',
    poster_path TEXT NOT NULL DEFAULT '',
    upstream_uri TEXT NOT NULL DEFAULT '',
    account_id TEXT NOT NULL DEFAULT '',
    api_key_id TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    credits REAL NOT NULL DEFAULT 0,
    billing_type TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    finished_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_media_kind_created
    ON media_jobs(kind, created_at DESC);

CREATE TABLE IF NOT EXISTS admin_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL,
    prefix TEXT NOT NULL,
    scope TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    expires_at INTEGER,
    created_at INTEGER NOT NULL,
    created_by TEXT NOT NULL DEFAULT '',
    last_used_at INTEGER,
    last_used_ip TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_admin_tokens_prefix
    ON admin_tokens(prefix);

CREATE TABLE IF NOT EXISTS api_key_panel_ids (
    panel_id INTEGER PRIMARY KEY AUTOINCREMENT,
    key_id TEXT NOT NULL UNIQUE
);

-- 多 worker 共享状态：每个在途请求一行，带过期时间；worker 退出后按过期清理
CREATE TABLE IF NOT EXISTS account_inflight (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    owner_pid INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_account_inflight_account
    ON account_inflight(account_id, expires_at);

-- 跨进程锁与主 worker 租约：名字唯一，持有者带过期时间
CREATE TABLE IF NOT EXISTS runtime_locks (
    name TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    expires_at REAL NOT NULL
);

-- 登录失败限流：多 worker 共享，按 key 统计时间窗口内的失败次数
CREATE TABLE IF NOT EXISTS login_failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_login_failures_key ON login_failures(key, at);

-- 管理台实时事件：多 worker 下用表轮询代替进程内队列
CREATE TABLE IF NOT EXISTS bus_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    payload TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
"""

DEVICE_COLUMNS = {
    "device_name": "TEXT NOT NULL DEFAULT ''",
    "device_model": "TEXT NOT NULL DEFAULT ''",
    "device_manufacturer": "TEXT NOT NULL DEFAULT ''",
    "cpu_manufacturer": "TEXT NOT NULL DEFAULT ''",
    "cpu_brand": "TEXT NOT NULL DEFAULT ''",
    "cpu_model": "TEXT NOT NULL DEFAULT ''",
    "cpu_family": "TEXT NOT NULL DEFAULT ''",
    "cpu_stepping": "TEXT NOT NULL DEFAULT ''",
    "cpu_speed": "REAL NOT NULL DEFAULT 0",
    "cpu_count": "INTEGER NOT NULL DEFAULT 0",
    "memory": "INTEGER NOT NULL DEFAULT 0",
    "os_name": "TEXT NOT NULL DEFAULT ''",
    "os_release": "TEXT NOT NULL DEFAULT ''",
    "os_kernel": "TEXT NOT NULL DEFAULT ''",
    "platform": "TEXT NOT NULL DEFAULT ''",
    "platform_code": "TEXT NOT NULL DEFAULT ''",
    "device_class": "TEXT NOT NULL DEFAULT ''",
    "screen_width": "INTEGER NOT NULL DEFAULT 0",
    "screen_height": "INTEGER NOT NULL DEFAULT 0",
    "language": "TEXT NOT NULL DEFAULT ''",
    "public_key": "TEXT NOT NULL DEFAULT ''",
}

ACCOUNT_COLUMNS = {
    "note": "TEXT NOT NULL DEFAULT ''",
    # 后台列表与轮转使用的排序位；同值时按导入时间排
    "sort_order": "INTEGER NOT NULL DEFAULT 0",
    # 账号级「模型请求」开关：关掉只停止对外供模型，签到与令牌刷新照常
    "model_requests_enabled": "INTEGER NOT NULL DEFAULT 1",
    # 所属账号池；空表示未分组
    "pool_id": "TEXT NOT NULL DEFAULT ''",
}

POOL_COLUMNS = {
    # 是否参与每日自动签到；关掉后该池的账号仍可手动签到
    "checkin_enabled": "INTEGER NOT NULL DEFAULT 1",
}

API_KEY_COLUMNS = {
    "note": "TEXT NOT NULL DEFAULT ''",
    # Key 级账号绑定：逗号分隔的 account_id，空表示全部账号。
    # 填了之后该 Key 只在这些账号里挑号，绑定的账号全不可用时直接 503，
    # 不回落其他账号，否则绑定等于没绑。
    "allowed_accounts": "TEXT NOT NULL DEFAULT ''",
    # 服务账号池：非空时该 Key 只用这个池里的账号，优先于 allowed_accounts
    "pool_id": "TEXT NOT NULL DEFAULT ''",
    # 明文密钥用 master.key 加密保存，供后台多次复制；旧版本创建的 Key 为空
    "key_secret": "TEXT NOT NULL DEFAULT ''",
}

IMPORT_CODE_COLUMNS = {
    # 用这个导入码进来的账号放进哪个池；空表示未分组
    "pool_id": "TEXT NOT NULL DEFAULT ''",
}

CREDIT_COLUMNS = {
    # 自上次校准（积分刷新）以来已经结算掉的积分。有效余额 = balance - spent，
    # 这样两次刷新之间也能及时把耗尽的账号挡在选号之外。
    "spent": "REAL NOT NULL DEFAULT 0",
}

MEDIA_COLUMNS = {
    # 公开生成接口创建的任务归属；空表示后台/本机创建
    "api_key_id": "TEXT NOT NULL DEFAULT ''",
    # 公开接口的 Idempotency-Key；空表示不做幂等
    "idempotency_key": "TEXT NOT NULL DEFAULT ''",
}

USAGE_COLUMNS = {
    "source_ip": "TEXT NOT NULL DEFAULT ''",
    "client": "TEXT NOT NULL DEFAULT ''",
    "reasoning_effort": "TEXT NOT NULL DEFAULT ''",
    "context_window": "INTEGER NOT NULL DEFAULT 0",
    # 账单回查补上的真实数据：流式事件不报缓存命中，只有账单里有
    "cached_tokens": "INTEGER NOT NULL DEFAULT 0",
    "credits": "REAL NOT NULL DEFAULT 0",
    # 账单是否查到了。查不到时 cached/credits 是 0，不能当成"没命中"统计
    "billing_ok": "INTEGER NOT NULL DEFAULT 0",
    # 请求所属对话，用来统计单个对话累计消耗了多少积分
    "conversation_key": "TEXT NOT NULL DEFAULT ''",
    # 本轮请求是否带了工具定义、响应里是否真的产出了工具调用
    "tools_used": "INTEGER NOT NULL DEFAULT 0",
    "tool_calls": "INTEGER NOT NULL DEFAULT 0",
    # 实际走的通道：native=原生工具，raw=IDE 文本桥，web=Web 通道；
    # 空表示旧日志或非对话请求。用来区分「原生调用」与「回退文本桥」。
    "transport": "TEXT NOT NULL DEFAULT ''",
    # 本轮是否因输出额度耗尽丢掉了残缺的工具调用（行为不变，只做可观测）
    "truncated": "INTEGER NOT NULL DEFAULT 0",
    # 扣费类型：bill=真实账单，observed=观测扣费，unmetered=未观测到扣费，
    # unknown=未知；聊天请求账单回查成功后由 attach_billing 标成 bill
    "billing_type": "TEXT NOT NULL DEFAULT ''",
}


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).expanduser().parent.mkdir(parents=True, exist_ok=True)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        # 先设 busy_timeout 再动 journal_mode：多进程同时连接时，等锁而不是立刻报错
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _rebuild_native_slots(conn: sqlite3.Connection) -> None:
        """旧版 native_* 单槽表改成按上游会话分行。

        单槽表的主键只有 conversation_key，并发的分支会互相覆盖；新表用
        (conversation_key, conversation_id) 复合主键。SQLite 不能改主键，
        这里改名旧表、按 SCHEMA 重建、再把行搬过去。
        """

        stale = []
        for table in ("native_sessions",):
            info = conn.execute(f"PRAGMA table_info({table})").fetchall()
            if not info:
                continue
            pk = [row["name"] for row in info if row["pk"]]
            if pk != ["conversation_key", "conversation_id"]:
                stale.append(table)
        if not stale:
            return
        for table in stale:
            conn.execute(f"DROP TABLE IF EXISTS {table}_single")
            conn.execute(f"ALTER TABLE {table} RENAME TO {table}_single")
        conn.executescript(SCHEMA)
        for table, columns in (
            (
                "native_sessions",
                "conversation_key, conversation_id, task_id, agent_run_id, "
                "account_id, request_seq, pending, updated_at",
            ),
        ):
            if table not in stale:
                continue
            conn.execute(
                f"INSERT OR REPLACE INTO {table}({columns}) "
                f"SELECT {columns} FROM {table}_single"
            )
            conn.execute(f"DROP TABLE {table}_single")

    def migrate(self) -> None:
        # 多 worker 同时启动时串行迁移，避免并发 ALTER 撞列
        lock_fd: int | None = None
        if self.path != ":memory:":
            try:
                from . import runtime

                lock_fd = runtime.acquire_file_lock_wait(
                    self.path + ".migrate.lock", timeout=60.0
                )
            except Exception:
                lock_fd = None
        conn = self.connect()
        try:
            conn.executescript(SCHEMA)
            self._rebuild_native_slots(conn)
            existing = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(account_devices)").fetchall()
            }
            for name, declaration in DEVICE_COLUMNS.items():
                if name not in existing:
                    conn.execute(
                        f"ALTER TABLE account_devices ADD COLUMN {name} {declaration}"
                    )
            for table, columns in (
                ("accounts", ACCOUNT_COLUMNS),
                ("account_pools", POOL_COLUMNS),
                ("api_keys", API_KEY_COLUMNS),
                ("usage_events", USAGE_COLUMNS),
                ("media_jobs", MEDIA_COLUMNS),
                ("import_codes", IMPORT_CODE_COLUMNS),
                ("credit_balance", CREDIT_COLUMNS),
                ("response_history", {"api_key_id": "TEXT NOT NULL DEFAULT ''"}),
                (
                    "native_sessions",
                    {
                        "protocol": "TEXT NOT NULL DEFAULT 'v3'",
                        "context_id": "TEXT NOT NULL DEFAULT ''",
                        "user_message_id": "TEXT NOT NULL DEFAULT ''",
                        "history_ids": "TEXT NOT NULL DEFAULT '[]'",
                        "histories": "TEXT NOT NULL DEFAULT '[]'",
                        "auto_results": "TEXT NOT NULL DEFAULT '[]'",
                        "after_compaction": "INTEGER NOT NULL DEFAULT 0",
                        "family": "TEXT NOT NULL DEFAULT ''",
                        "model": "TEXT NOT NULL DEFAULT ''",
                    },
                ),
            ):
                present = {
                    row["name"]
                    for row in conn.execute(
                        f"PRAGMA table_info({table})"
                    ).fetchall()
                }
                for name, declaration in columns.items():
                    if name not in present:
                        conn.execute(
                            f"ALTER TABLE {table} ADD COLUMN {name} {declaration}"
                        )
            # 索引依赖上面补的列，必须等 ALTER 之后再建
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_idempotency "
                "ON media_jobs(api_key_id, idempotency_key)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_accounts_pool ON accounts(pool_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_family "
                "ON native_sessions(family, updated_at DESC)"
            )
            # 旧日志没有扣费类型：已经回查到账单的标 bill，其余标 unknown。
            # 新写入的聊天事件默认 unknown，attach_billing 成功后再改成 bill。
            conn.execute(
                "UPDATE usage_events SET billing_type = 'bill' "
                "WHERE billing_type = '' AND billing_ok = 1"
            )
            conn.execute(
                "UPDATE usage_events SET billing_type = 'unknown' "
                "WHERE billing_type = ''"
            )
            # 首次建 usage_daily 时用现存的调用日志回填一次；之后的增量
            # 由写入路径维护，日志被裁剪不会再影响趋势和收支
            if not conn.execute(
                "SELECT 1 FROM settings WHERE key = 'usage_daily_backfill_v1'"
            ).fetchone():
                billed = "billing_ok = 1 AND prompt_tokens > 0"
                conn.execute(
                    "INSERT INTO usage_daily(day, requests, errors, prompt_tokens, "
                    "completion_tokens, total_tokens, cached_tokens, credits, "
                    "billed_cached, billed_prompt, billed_count, "
                    "first_token_total, first_token_count, updated_at) "
                    "SELECT date(created_at, 'unixepoch', 'localtime'), COUNT(*), "
                    "SUM(CASE WHEN status >= 400 THEN 1 ELSE 0 END), "
                    "SUM(prompt_tokens), SUM(completion_tokens), SUM(total_tokens), "
                    "SUM(cached_tokens), SUM(credits), "
                    f"SUM(CASE WHEN {billed} THEN cached_tokens ELSE 0 END), "
                    f"SUM(CASE WHEN {billed} THEN prompt_tokens ELSE 0 END), "
                    f"SUM(CASE WHEN {billed} THEN 1 ELSE 0 END), "
                    "SUM(CASE WHEN first_token_ms > 0 THEN first_token_ms ELSE 0 END), "
                    "SUM(CASE WHEN first_token_ms > 0 THEN 1 ELSE 0 END), ? "
                    "FROM usage_events GROUP BY 1 "
                    "ON CONFLICT(day) DO NOTHING",
                    (int(time.time()),),
                )
                conn.execute(
                    "INSERT INTO settings(key, value, updated_at) VALUES(?,?,?)",
                    ("usage_daily_backfill_v1", "1", int(time.time())),
                )
            conn.commit()
        finally:
            conn.close()
            if lock_fd is not None:
                try:
                    runtime.release_instance_lock(lock_fd)
                except Exception:
                    pass

    def get_setting(self, key: str, default: str = "") -> str:
        with self.read() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        now = int(time.time())
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at",
                (key, value, now),
            )
