from __future__ import annotations

import datetime as dt
import ipaddress
import json
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Optional

from .db import Database
from .security import SecretBox, hash_token, new_token, now_ts

# 调用日志只保留最近这么多条
USAGE_EVENT_LIMIT = 10000

# 自定义密钥长度限制：必须大于 8 位，最多 128 位
CUSTOM_KEY_MIN_LENGTH = 9
CUSTOM_KEY_MAX_LENGTH = 128

# 估算公式：积分 = 倍率 × (未缓存输入×a + 缓存输入×b + 输出×c) × 1e-6
# 初值来自实测：deepseek-v4-flash 未缓存约 570 积分/百万 token/每倍倍率；
# 缓存约为未缓存的 2–3%；输出按输入的约 3 倍。后台会按真实账单校准。
ESTIMATE_DEFAULTS = {"a": 570.0, "b": 14.0, "c": 1600.0}
_COST_CACHE: dict[str, Any] = {"at": 0.0, "path": "", "map": {}}


@dataclass
class ApiKeyRecord:
    id: str
    name: str
    note: str
    prefix: str
    scopes: str
    allowed_ips: str
    allowed_accounts: str
    quota_tokens: int
    quota_requests: int
    used_tokens: int
    used_requests: int
    created_at: int
    updated_at: int
    last_used_at: Optional[int]
    expires_at: Optional[int]
    disabled: bool
    # 服务账号池；空表示不限定（或按 allowed_accounts）
    pool_id: str = ""
    # 完整密钥明文（从加密列解密）；旧版本创建的 Key 无法恢复，为空
    secret: str = ""

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "note": self.note,
            "prefix": self.prefix,
            "scopes": [
                item.strip()
                for item in self.scopes.split(",")
                if item.strip()
            ],
            "allowed_ips": self.allowed_ips,
            # 空列表 = 全部账号；非空时该 Key 只在这些账号里挑号
            "allowed_accounts": [
                item.strip()
                for item in self.allowed_accounts.split(",")
                if item.strip()
            ],
            "pool_id": self.pool_id,
            "quota_tokens": self.quota_tokens,
            "quota_requests": self.quota_requests,
            "used_tokens": self.used_tokens,
            "used_requests": self.used_requests,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_used_at": self.last_used_at,
            "expires_at": self.expires_at,
            "disabled": self.disabled,
            "secret": self.secret,
        }


def _record_from_row(
    row: Any, secrets: Optional[SecretBox] = None
) -> ApiKeyRecord:
    secret = ""
    if secrets is not None and "key_secret" in row.keys() and row["key_secret"]:
        try:
            secret = secrets.decrypt(str(row["key_secret"]))
        except Exception:
            secret = ""
    return ApiKeyRecord(
        id=str(row["id"]),
        name=str(row["name"]),
        note=str(row["note"]) if "note" in row.keys() else "",
        prefix=str(row["prefix"]),
        scopes=str(row["scopes"]),
        allowed_ips=str(row["allowed_ips"]),
        allowed_accounts=(
            str(row["allowed_accounts"])
            if "allowed_accounts" in row.keys()
            else ""
        ),
        quota_tokens=int(row["quota_tokens"]),
        quota_requests=int(row["quota_requests"]),
        used_tokens=int(row["used_tokens"]),
        used_requests=int(row["used_requests"]),
        created_at=int(row["created_at"]),
        updated_at=int(row["updated_at"]),
        last_used_at=int(row["last_used_at"]) if row["last_used_at"] is not None else None,
        expires_at=int(row["expires_at"]) if row["expires_at"] is not None else None,
        disabled=bool(row["disabled"]),
        pool_id=str(row["pool_id"]) if "pool_id" in row.keys() else "",
        secret=secret,
    )


def _ip_allowed(allowed_ips: str, client_ip: str) -> bool:
    rules = [
        item.strip()
        for item in str(allowed_ips or "")
        .replace("\r", ",")
        .replace("\n", ",")
        .split(",")
        if item.strip()
    ]
    if not rules:
        return True
    try:
        address = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    for rule in rules:
        try:
            if "/" in rule:
                if address in ipaddress.ip_network(rule, strict=False):
                    return True
            elif address == ipaddress.ip_address(rule):
                return True
        except ValueError:
            continue
    return False


def _normalize_scopes(value: str) -> str:
    seen: list[str] = []
    for item in str(value or "").split(","):
        scope = item.strip()
        if scope and scope not in seen:
            seen.append(scope)
    return ",".join(seen) or "chat,models"


def _normalize_accounts(value: Any) -> str:
    """允许逗号字符串或列表；去重、去空格，空表示全部账号。"""

    if isinstance(value, (list, tuple, set)):
        items = [str(item) for item in value]
    else:
        items = str(value or "").split(",")
    seen: list[str] = []
    for item in items:
        account_id = item.strip()[:64]
        if account_id and account_id not in seen:
            seen.append(account_id)
    return ",".join(seen)


def _normalize_custom_token(value: str) -> str:
    """自定义密钥：留空表示随机生成；否则必须大于 8 位且不含空白/控制字符。"""

    token = str(value or "").strip()
    if not token:
        return ""
    if len(token) < CUSTOM_KEY_MIN_LENGTH:
        raise ValueError(f"自定义密钥需大于 8 位（至少 {CUSTOM_KEY_MIN_LENGTH} 位）")
    if len(token) > CUSTOM_KEY_MAX_LENGTH:
        raise ValueError(f"自定义密钥最多 {CUSTOM_KEY_MAX_LENGTH} 位")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in token):
        raise ValueError("自定义密钥不能包含空白或控制字符")
    return token


def _model_costs(db: Any, ttl: float = 600.0) -> dict[str, float]:
    """模型目录里的计费倍率（usage_cost），带短期缓存。"""

    path = str(getattr(db, "path", ""))
    if (
        _COST_CACHE["map"]
        and _COST_CACHE["path"] == path
        and time.time() - float(_COST_CACHE["at"] or 0.0) < ttl
    ):
        return _COST_CACHE["map"]
    costs: dict[str, float] = {}
    try:
        with db.read() as conn:
            row = conn.execute(
                "SELECT payload FROM model_catalog_snapshot WHERE scope = 'ide'"
            ).fetchone()
        payload = json.loads(row["payload"]) if row and row["payload"] else {}
        for group in (payload.get("groups") or {}).values():
            for model in group.get("models") or []:
                name = str(model.get("config_name") or "").lower()
                value = model.get("usage_cost")
                if name and isinstance(value, (int, float)):
                    costs[name] = max(costs.get(name, 0.0), float(value))
    except Exception:
        costs = {}
    _COST_CACHE.update({"at": time.time(), "path": path, "map": costs})
    return costs


def estimate_coefficients(db: Any) -> dict[str, float]:
    """当前使用的估算系数；没有校准过就用实测初值。"""

    result = dict(ESTIMATE_DEFAULTS)
    try:
        raw = db.get_setting("billing:estimate_coef")
        data = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        data = None
    if isinstance(data, dict):
        for key in result:
            value = data.get(key)
            if isinstance(value, (int, float)) and float(value) >= 0:
                result[key] = float(value)
    return result


def _account_cache_ratio(db: Any, account_id: str) -> float:
    """账号最近的缓存命中比例，用来估缓存 token 数。"""

    with db.read() as conn:
        row = conn.execute(
            "SELECT SUM(cached_tokens) AS cached, SUM(prompt_tokens) AS prompt "
            "FROM (SELECT cached_tokens, prompt_tokens FROM usage_events "
            "WHERE account_id = ? AND billing_ok = 1 AND billing_type = 'bill' "
            "AND prompt_tokens > 0 ORDER BY id DESC LIMIT 200)",
            (account_id,),
        ).fetchone()
    total = float(row["prompt"] or 0)
    if total <= 0:
        return 0.0
    return min(1.0, max(0.0, float(row["cached"] or 0.0) / total))


def estimate_credits_for(
    db: Any,
    account_id: str,
    prompt_tokens: int,
    *,
    model: str = "",
    completion_tokens: int = 0,
    cached_tokens: Optional[int] = None,
) -> tuple[int, float]:
    """估算积分与缓存 token。

    优先用「模型倍率 ×（未缓存输入/缓存输入/输出）」线性公式；模型不在目录
    或没有倍率时退回按账号最近真实账单的平均单价。
    """

    prompt = max(0, int(prompt_tokens or 0))
    if prompt <= 0:
        return 0, 0.0
    ratio = _account_cache_ratio(db, account_id)
    cached = (
        min(prompt, max(0, int(cached_tokens)))
        if cached_tokens is not None
        else min(prompt, int(round(prompt * ratio)))
    )
    cost = _model_costs(db).get(str(model or "").strip().lower())
    if cost and cost > 0:
        coef = estimate_coefficients(db)
        uncached = max(0.0, prompt - cached)
        credits = cost * (
            coef["a"] * uncached
            + coef["b"] * cached
            + coef["c"] * max(0, int(completion_tokens or 0))
        ) * 1e-6
        if credits > 0:
            return cached, round(credits, 4)

    def rates(conn: Any, where: str, args: tuple) -> tuple[float, float]:
        row = conn.execute(
            f"SELECT SUM(credits) AS credits, SUM(cached_tokens) AS cached, "
            f"SUM(prompt_tokens) AS prompt FROM (SELECT credits, cached_tokens, "
            f"prompt_tokens FROM usage_events WHERE {where} AND billing_ok = 1 "
            f"AND billing_type = 'bill' AND prompt_tokens > 0 ORDER BY id DESC LIMIT 200)",
            args,
        ).fetchone()
        total = float(row["prompt"] or 0)
        if total <= 0:
            return 0.0, 0.0
        return (
            max(0.0, float(row["credits"] or 0.0)) / total,
            min(1.0, max(0.0, float(row["cached"] or 0.0)) / total),
        )

    with db.read() as conn:
        credit_rate, cache_rate = rates(conn, "account_id = ?", (account_id,))
        if credit_rate <= 0:
            credit_rate, cache_rate = rates(conn, "1 = 1", ())
    if credit_rate <= 0:
        return 0, 0.0
    cached = min(prompt, int(round(prompt * cache_rate)))
    return cached, round(prompt * credit_rate, 4)


def calibrate_estimate_coefficients(
    db: Any, *, min_rows: int = 30, lookback: int = 500
) -> dict[str, Any]:
    """用文本通道的真实账单拟合 a/b/c，结果写入 settings 供估算使用。

    只取 prompt ≥ 5000 的行：小额请求的积分被上游四舍五入到 0.01，
    用来拟合会把系数带偏。
    """

    costs = _model_costs(db, ttl=0.0)
    with db.read() as conn:
        rows = conn.execute(
            "SELECT model, prompt_tokens, cached_tokens, completion_tokens, credits "
            "FROM usage_events WHERE billing_type = 'bill' AND billing_ok = 1 "
            "AND transport IN ('', 'raw') AND prompt_tokens >= 5000 AND credits > 0 "
            "ORDER BY id DESC LIMIT ?",
            (int(lookback),),
        ).fetchall()
    samples = []
    for row in rows:
        factor = costs.get(str(row["model"] or "").lower())
        if not factor:
            continue
        prompt = float(row["prompt_tokens"])
        cached = min(prompt, float(row["cached_tokens"] or 0))
        output = float(row["completion_tokens"] or 0)
        samples.append(
            (
                factor * (prompt - cached),
                factor * cached,
                factor * output,
                float(row["credits"]) * 1e6,
            )
        )
    if len(samples) < min_rows:
        return {"updated": False, "rows": len(samples), "reason": "样本不足"}

    # 正规方程 3x3：min Σ(a·x1 + b·x2 + c·x3 - y)²
    matrix = [[0.0] * 3 for _ in range(3)]
    vector = [0.0] * 3
    for x1, x2, x3, y in samples:
        x = (x1, x2, x3)
        for i in range(3):
            vector[i] += x[i] * y
            for j in range(3):
                matrix[i][j] += x[i] * x[j]
    aug = [matrix[i][:] + [vector[i]] for i in range(3)]
    for col in range(3):
        pivot = max(range(col, 3), key=lambda r: abs(aug[r][col]))
        aug[col], aug[pivot] = aug[pivot], aug[col]
        if abs(aug[col][col]) < 1e-9:
            return {"updated": False, "rows": len(samples), "reason": "样本不具区分度"}
        for r in range(3):
            if r == col:
                continue
            f = aug[r][col] / aug[col][col]
            for c in range(col, 4):
                aug[r][c] -= f * aug[col][c]
    a, b, c = (aug[i][3] / aug[i][i] for i in range(3))
    # 夹到合理范围：未缓存单价 50–5000、缓存不高于未缓存、输出不高于 20 倍输入
    a = min(5000.0, max(50.0, a))
    b = min(a, max(0.0, b))
    c = min(a * 20, max(0.0, c))
    coef = {"a": round(a, 4), "b": round(b, 4), "c": round(c, 4)}
    db.set_setting("billing:estimate_coef", json.dumps(coef))

    errors = []
    for x1, x2, x3, y in samples:
        predicted = (coef["a"] * x1 + coef["b"] * x2 + coef["c"] * x3) / 1e6
        actual = y / 1e6
        if actual > 0 and predicted > 0:
            errors.append(abs(predicted - actual) / actual)
    errors.sort()
    median = errors[len(errors) // 2] if errors else 0.0
    within20 = sum(1 for e in errors if e <= 0.2) / len(errors) if errors else 0.0
    return {
        "updated": True,
        "rows": len(samples),
        "coef": coef,
        "median_error": round(median * 100, 1),
        "within_20pct": round(within20 * 100, 1),
    }


def estimate_stale_credits(db: Any, *, older_than: int = 60, limit: int = 500) -> int:
    """兜底：把超过 ``older_than`` 秒仍未结算的成功请求按估算补上。"""

    cutoff = now_ts() - max(0, int(older_than))
    with db.read() as conn:
        rows = conn.execute(
            "SELECT id, request_id, account_id, model, prompt_tokens, cached_tokens, "
            "completion_tokens, date(created_at, 'unixepoch', 'localtime') AS day "
            "FROM usage_events WHERE billing_type = 'unknown' AND status = 200 "
            "AND prompt_tokens > 0 AND created_at <= ? ORDER BY id LIMIT ?",
            (cutoff, int(limit)),
        ).fetchall()
    if not rows:
        return 0
    cache: dict[tuple, tuple[int, float]] = {}
    updates = []
    for row in rows:
        account_id = str(row["account_id"] or "")
        prompt = int(row["prompt_tokens"] or 0)
        stored_cached = int(row["cached_tokens"] or 0)
        key = (account_id, prompt, str(row["model"] or ""), int(row["completion_tokens"] or 0),
               stored_cached or None)
        if key not in cache:
            cache[key] = estimate_credits_for(
                db,
                account_id,
                prompt,
                model=str(row["model"] or ""),
                completion_tokens=int(row["completion_tokens"] or 0),
                cached_tokens=stored_cached or None,
            )
        cached, credits = cache[key]
        if credits <= 0:
            continue
        updates.append((cached, credits, int(row["id"]), str(row["day"])))
    if not updates:
        return 0
    now = now_ts()
    with db.tx() as conn:
        for cached, credits, row_id, day in updates:
            conn.execute(
                "UPDATE usage_events SET cached_tokens = ?, credits = ?, "
                "billing_type = 'estimated' WHERE id = ?",
                (cached, credits, row_id),
            )
            conn.execute(
                "INSERT OR IGNORE INTO usage_daily(day, updated_at) VALUES(?, ?)",
                (day, now),
            )
            conn.execute(
                "UPDATE usage_daily SET credits = credits + ?, "
                "cached_tokens = cached_tokens + ? WHERE day = ?",
                (credits, cached, day),
            )
    return len(updates)


class ApiKeyStore:
    def __init__(self, db: Database, secrets: Optional[SecretBox] = None) -> None:
        self.db = db
        self.secrets = secrets

    def create(
        self,
        *,
        name: str,
        note: str = "",
        scopes: str = "chat,models",
        allowed_ips: str = "",
        allowed_accounts: Any = "",
        pool_id: str = "",
        quota_tokens: int = 0,
        quota_requests: int = 0,
        expires_at: Optional[int] = None,
        token: str = "",
    ) -> tuple[ApiKeyRecord, str]:
        key_id = "key_" + new_token(12)
        plaintext = _normalize_custom_token(token) or ("tm_" + new_token(32))
        secret = self.secrets.encrypt(plaintext) if self.secrets is not None else ""
        now = now_ts()
        try:
            with self.db.tx() as conn:
                conn.execute(
                    "INSERT INTO api_keys(id, name, note, key_hash, prefix, scopes, allowed_ips, "
                    "allowed_accounts, pool_id, quota_tokens, quota_requests, used_tokens, "
                    "used_requests, created_at, updated_at, expires_at, disabled, key_secret) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,0,0,?,?,?,0,?)",
                    (
                        key_id,
                        name.strip(),
                        note.strip(),
                        hash_token(plaintext),
                        plaintext[:12],
                        _normalize_scopes(scopes),
                        allowed_ips,
                        _normalize_accounts(allowed_accounts),
                        str(pool_id or "")[:64],
                        max(0, int(quota_tokens)),
                        max(0, int(quota_requests)),
                        now,
                        now,
                        expires_at,
                        secret,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise ValueError("密钥已存在") from exc
        record = self.get(key_id)
        if record is None:
            raise RuntimeError("api key insert failed")
        return record, plaintext

    def list(self) -> list[ApiKeyRecord]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM api_keys ORDER BY created_at DESC"
            ).fetchall()
        return [_record_from_row(row, self.secrets) for row in rows]

    def get(self, key_id: str) -> Optional[ApiKeyRecord]:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM api_keys WHERE id = ?", (key_id,)
            ).fetchone()
        return _record_from_row(row, self.secrets) if row else None

    def find_by_token(self, token: str) -> Optional[ApiKeyRecord]:
        if not token:
            return None
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM api_keys WHERE key_hash = ?", (hash_token(token),)
            ).fetchone()
        return _record_from_row(row) if row else None

    def authorize(
        self, token: str, client_ip: str
    ) -> tuple[Optional[ApiKeyRecord], str]:
        record = self.find_by_token(token)
        if record is None:
            return None, "invalid api key"
        if record.disabled:
            return None, "api key disabled"
        if record.expires_at and record.expires_at <= now_ts():
            return None, "api key expired"
        if not _ip_allowed(record.allowed_ips, client_ip):
            return None, "api key ip not allowed"
        if record.quota_requests and record.used_requests >= record.quota_requests:
            return None, "api key request quota exceeded"
        if record.quota_tokens and record.used_tokens >= record.quota_tokens:
            return None, "api key token quota exceeded"
        return record, ""

    def update(self, key_id: str, fields: dict[str, Any]) -> Optional[ApiKeyRecord]:
        allowed = {
            "name",
            "note",
            "scopes",
            "allowed_ips",
            "allowed_accounts",
            "pool_id",
            "quota_tokens",
            "quota_requests",
            "expires_at",
            "disabled",
        }
        updates = {key: value for key, value in fields.items() if key in allowed}
        if updates:
            if "scopes" in updates:
                updates["scopes"] = _normalize_scopes(str(updates["scopes"]))
            if "allowed_accounts" in updates:
                updates["allowed_accounts"] = _normalize_accounts(
                    updates["allowed_accounts"]
                )
            if "pool_id" in updates:
                updates["pool_id"] = str(updates["pool_id"] or "")[:64]
            if "name" in updates:
                updates["name"] = str(updates["name"]).strip()
            if "note" in updates:
                updates["note"] = str(updates["note"]).strip()[:200]
            if "disabled" in updates:
                updates["disabled"] = 1 if updates["disabled"] else 0
            updates["updated_at"] = now_ts()
            assignments = ", ".join(f"{key} = ?" for key in updates)
            with self.db.tx() as conn:
                conn.execute(
                    f"UPDATE api_keys SET {assignments} WHERE id = ?",
                    (*updates.values(), key_id),
                )
        return self.get(key_id)

    def delete(self, key_id: str) -> None:
        with self.db.tx() as conn:
            conn.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))

    def reset_usage(self, key_id: str) -> Optional[ApiKeyRecord]:
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE api_keys SET used_tokens = 0, used_requests = 0, "
                "updated_at = ? WHERE id = ?",
                (now_ts(), key_id),
            )
        return self.get(key_id)

    def record_usage(
        self,
        key_id: str,
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
    ) -> None:
        if not key_id:
            return
        total = int(total_tokens or (prompt_tokens + completion_tokens) or 0)
        now = now_ts()
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE api_keys SET used_tokens = used_tokens + ?, "
                "used_requests = used_requests + 1, last_used_at = ?, "
                "updated_at = ? WHERE id = ?",
                (total, now, now, key_id),
            )

    def add_event(
        self,
        *,
        request_id: str,
        api_key_id: str = "",
        account_id: str = "",
        model: str = "",
        endpoint: str = "",
        status: int = 0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        first_token_ms: int = 0,
        latency_ms: int = 0,
        error: str = "",
        source_ip: str = "",
        client: str = "",
        reasoning_effort: str = "",
        context_window: int = 0,
        cached_tokens: int = 0,
        credits: float = 0.0,
        conversation_key: str = "",
        tools_used: bool = False,
        tool_calls: int = 0,
        transport: str = "",
        truncated: bool = False,
        billing_ok: bool = False,
        billing_type: str = "unknown",
    ) -> None:
        now = now_ts()
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO usage_events(request_id, api_key_id, account_id, model, "
                "endpoint, status, prompt_tokens, completion_tokens, total_tokens, "
                "first_token_ms, latency_ms, error, source_ip, client, "
                "reasoning_effort, context_window, cached_tokens, credits, "
                "conversation_key, tools_used, tool_calls, transport, truncated, "
                "billing_ok, billing_type, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    request_id,
                    api_key_id,
                    account_id,
                    model,
                    endpoint,
                    int(status),
                    int(prompt_tokens),
                    int(completion_tokens),
                    int(total_tokens),
                    int(first_token_ms),
                    int(latency_ms),
                    str(error or "")[:1000],
                    str(source_ip or "")[:64],
                    str(client or "")[:64],
                    str(reasoning_effort or "")[:32],
                    int(context_window or 0),
                    int(cached_tokens or 0),
                    float(credits or 0.0),
                    str(conversation_key or "")[:200],
                    1 if tools_used else 0,
                    int(tool_calls or 0),
                    str(transport or "")[:16],
                    1 if truncated else 0,
                    1 if billing_ok else 0,
                    str(billing_type or "unknown")[:32],
                    now,
                ),
            )
            # 每日汇总单独累加：调用日志会被裁到 10000 条，趋势和收支不能
            # 读日志表，否则数据会随着裁剪凭空变少
            day = dt.date.fromtimestamp(now).isoformat()
            conn.execute(
                "INSERT OR IGNORE INTO usage_daily(day, updated_at) VALUES(?, ?)",
                (day, now),
            )
            ft = int(first_token_ms or 0)
            conn.execute(
                "UPDATE usage_daily SET requests = requests + 1, "
                "errors = errors + ?, prompt_tokens = prompt_tokens + ?, "
                "completion_tokens = completion_tokens + ?, "
                "total_tokens = total_tokens + ?, "
                "cached_tokens = cached_tokens + ?, credits = credits + ?, "
                "first_token_total = first_token_total + ?, "
                "first_token_count = first_token_count + ?, updated_at = ? "
                "WHERE day = ?",
                (
                    1 if int(status) >= 400 else 0,
                    int(prompt_tokens),
                    int(completion_tokens),
                    int(total_tokens),
                    int(cached_tokens or 0),
                    float(credits or 0.0),
                    ft if ft > 0 else 0,
                    1 if ft > 0 else 0,
                    now,
                    day,
                ),
            )
            # 调用日志只保留最近 USAGE_EVENT_LIMIT 条
            conn.execute(
                "DELETE FROM usage_events WHERE id <= ("
                "SELECT id FROM usage_events ORDER BY id DESC LIMIT 1 OFFSET ?)",
                (USAGE_EVENT_LIMIT,),
            )

    def estimate_credits(
        self,
        account_id: str,
        prompt_tokens: int,
        *,
        model: str = "",
        completion_tokens: int = 0,
        cached_tokens: Optional[int] = None,
    ) -> tuple[int, float]:
        """上游不给按轮账单时的估算值；实现见模块级 estimate_credits_for。"""

        return estimate_credits_for(
            self.db,
            account_id,
            prompt_tokens,
            model=model,
            completion_tokens=completion_tokens,
            cached_tokens=cached_tokens,
        )

    def cost_weight(
        self, prompt_tokens: int, cached_tokens: int = 0, completion_tokens: int = 0
    ) -> float:
        """积分分摊的权重：按未缓存输入、缓存输入、输出各自的单价折算。

        只按输入 token 平均分时，缓存命中高或输出很少的请求会被分到偏多的
        积分；系数与估算积分用的是同一套。
        """

        prompt = max(0, int(prompt_tokens or 0))
        cached = min(prompt, max(0, int(cached_tokens or 0)))
        completion = max(0, int(completion_tokens or 0))
        coef = estimate_coefficients(self.db)
        return coef["a"] * (prompt - cached) + coef["b"] * cached + coef["c"] * completion

    def attach_billing(
        self,
        request_id: str,
        *,
        cached_tokens: int = 0,
        credits: float = 0.0,
        estimated: bool = False,
    ) -> None:
        """把账单回查的结果补到已记录的那条用量上。

        同时标记 billing_ok：命中率统计只算查到的行，否则"查不到"会被
        当成"没命中"，把整体命中率拉低。每日汇总按增量同步修正，
        重复回查也不会重复计数。``estimated`` 表示上游没给出按轮账单、
        按账号最近单价折算出来的值：记为 estimated，不计入命中率分母。
        """

        if not request_id:
            return
        now = now_ts()
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT date(created_at, 'unixepoch', 'localtime') AS day, "
                "account_id, prompt_tokens, cached_tokens, credits, billing_ok "
                "FROM usage_events WHERE request_id = ? ORDER BY id DESC LIMIT 1",
                (request_id,),
            ).fetchone()
            if not row:
                return
            prompt = int(row["prompt_tokens"] or 0)
            new_cached = int(cached_tokens or 0)
            # 缓存命中不可能超过这条记录自己的输入；多轮请求的账单折算
            # 传进来偏大时在这里兜住，避免写入 cached > prompt 的脏行。
            if prompt > 0:
                new_cached = min(new_cached, prompt)
            new_credits = float(credits or 0.0)
            delta_cached = new_cached - int(row["cached_tokens"] or 0)
            delta_credits = new_credits - float(row["credits"] or 0.0)
            was_billed = bool(int(row["billing_ok"] or 0))
            conn.execute(
                "UPDATE usage_events SET cached_tokens = ?, credits = ?, "
                "billing_ok = ?, billing_type = ? WHERE request_id = ?",
                (
                    new_cached,
                    new_credits,
                    0 if estimated else 1,
                    "estimated" if estimated else "bill",
                    request_id,
                ),
            )
            billed_cached = 0
            billed_prompt = 0
            billed_count = 0
            if prompt > 0 and not estimated:
                if was_billed:
                    # 已经计过一次，只补差额
                    billed_cached = delta_cached
                else:
                    billed_cached = new_cached
                    billed_prompt = prompt
                    billed_count = 1
            day = str(row["day"])
            conn.execute(
                "INSERT OR IGNORE INTO usage_daily(day, updated_at) VALUES(?, ?)",
                (day, now),
            )
            conn.execute(
                "UPDATE usage_daily SET cached_tokens = cached_tokens + ?, "
                "credits = credits + ?, billed_cached = billed_cached + ?, "
                "billed_prompt = billed_prompt + ?, "
                "billed_count = billed_count + ?, updated_at = ? WHERE day = ?",
                (
                    delta_cached,
                    delta_credits,
                    billed_cached,
                    billed_prompt,
                    billed_count,
                    now,
                    day,
                ),
            )
            # 把这笔真实消耗记进账号的「自上次校准已花」，有效余额随之下降，
            # 选号的余额闸值不必等下一次定时刷新。
            if delta_credits > 0 and row["account_id"]:
                conn.execute(
                    "UPDATE credit_balance SET spent = COALESCE(spent, 0) + ? "
                    "WHERE account_id = ?",
                    (float(delta_credits), str(row["account_id"])),
                )

    def settle_billing(
        self,
        session_id: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_tokens: int = 0,
        credits: float = 0.0,
    ) -> dict[str, float]:
        """把账单的会话累计值换算成本次请求的增量。

        账单接口按会话返回累计用量，直接记录会让同一会话的每个请求都记一遍
        总额。这里记住上一次的累计值，只返回这次新增的部分。
        """

        if not session_id:
            return {"cached_tokens": float(cached_tokens), "credits": float(credits)}
        now = now_ts()
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT input_tokens, output_tokens, cached_tokens, credits "
                "FROM billing_state WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            previous = (
                dict(row)
                if row is not None
                else {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cached_tokens": 0,
                    "credits": 0.0,
                }
            )
            conn.execute(
                "INSERT INTO billing_state(session_id, input_tokens, output_tokens, "
                "cached_tokens, credits, updated_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "input_tokens=excluded.input_tokens, "
                "output_tokens=excluded.output_tokens, "
                "cached_tokens=excluded.cached_tokens, "
                "credits=excluded.credits, updated_at=excluded.updated_at",
                (
                    session_id,
                    int(input_tokens or 0),
                    int(output_tokens or 0),
                    int(cached_tokens or 0),
                    float(credits or 0.0),
                    now,
                ),
            )
        return {
            "input_tokens": max(
                0, int(input_tokens or 0) - int(previous["input_tokens"] or 0)
            ),
            "cached_tokens": max(
                0, int(cached_tokens or 0) - int(previous["cached_tokens"] or 0)
            ),
            "credits": max(
                0.0,
                round(float(credits or 0.0) - float(previous["credits"] or 0.0), 4),
            ),
        }

    def events(
        self,
        *,
        limit: int = 100,
        api_key_id: str = "",
        account_id: str = "",
        model: str = "",
    ) -> list[dict[str, Any]]:
        clauses = []
        values: list[Any] = []
        if api_key_id:
            clauses.append("api_key_id = ?")
            values.append(api_key_id)
        if account_id:
            clauses.append("account_id = ?")
            values.append(account_id)
        if model:
            clauses.append("model = ?")
            values.append(model)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        values.append(max(1, min(1000, int(limit))))
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM usage_events" + where + " ORDER BY id DESC LIMIT ?",
                tuple(values),
            ).fetchall()
        return [dict(row) for row in rows]

    def event_by_request_id(
        self, request_id: str, *, api_key_id: Optional[str] = None
    ) -> Optional[dict[str, Any]]:
        """按请求号取单条用量。

        api_key_id 非 None 时只在该 key 自己的记录里找，避免跨 key 越权读取。
        """

        if not request_id:
            return None
        clauses = ["request_id = ?"]
        values: list[Any] = [request_id]
        if api_key_id is not None:
            clauses.append("api_key_id = ?")
            values.append(api_key_id)
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM usage_events WHERE "
                + " AND ".join(clauses)
                + " ORDER BY id DESC LIMIT 1",
                tuple(values),
            ).fetchone()
        return dict(row) if row else None

    def usage_summary(
        self,
        *,
        days: int = 7,
        api_key_id: str = "",
        account_id: str = "",
        model: str = "",
    ) -> dict[str, Any]:
        since = now_ts() - max(1, min(3650, int(days))) * 86400
        clauses = ["created_at >= ?"]
        values: list[Any] = [since]
        if api_key_id:
            clauses.append("api_key_id = ?")
            values.append(api_key_id)
        if account_id:
            clauses.append("account_id = ?")
            values.append(account_id)
        if model:
            clauses.append("model = ?")
            values.append(model)
        where = " WHERE " + " AND ".join(clauses)
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT date(created_at, 'unixepoch', 'localtime') AS day, "
                "api_key_id, account_id, model, "
                "COUNT(*) AS requests, "
                "SUM(prompt_tokens) AS prompt_tokens, "
                "SUM(completion_tokens) AS completion_tokens, "
                "SUM(total_tokens) AS total_tokens, "
                "SUM(CASE WHEN status >= 400 THEN 1 ELSE 0 END) AS errors "
                "FROM usage_events" + where + " "
                "GROUP BY day, api_key_id, account_id, model "
                "ORDER BY day DESC, requests DESC",
                tuple(values),
            ).fetchall()
        return {
            "since": since,
            "days": days,
            "rows": [dict(row) for row in rows],
        }

    def purge_events(self, before: int) -> int:
        with self.db.tx() as conn:
            cursor = conn.execute(
                "DELETE FROM usage_events WHERE created_at < ?", (int(before),)
            )
        return int(cursor.rowcount or 0)
