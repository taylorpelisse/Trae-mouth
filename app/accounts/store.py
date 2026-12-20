from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Optional

from ..db import Database
from ..security import SecretBox, hash_token, new_token, now_ts
from .models import (
    AccountProfile,
    DeviceProfile,
    ImportedAccount,
    TokenBundle,
    normalize_device,
)

STATUS_ACTIVE = "active"
STATUS_DISABLED = "disabled"
STATUS_COOLDOWN = "cooldown"
STATUS_RELOGIN = "relogin_required"
STATUS_INVALID = "invalid"

# 每个账号保留的日志条数，超出后丢弃最旧的
ACCOUNT_EVENT_LIMIT = 1000
# 事件按前缀归类供后台筛选；历史事件不需要迁移
EVENT_CATEGORIES: dict[str, tuple[str, ...]] = {
    "checkin": ("checkin_",),
    "token": ("token_",),
    "credit": ("credit_",),
    "maintenance": ("keepalive_", "catalog_", "maintenance_"),
    "status": ("status_",),
    "account": ("account_",),
}
EVENT_PREFIXES = tuple(
    prefix for prefixes in EVENT_CATEGORIES.values() for prefix in prefixes
)


def event_category(event: str) -> str:
    text = str(event or "")
    for category, prefixes in EVENT_CATEGORIES.items():
        if text.startswith(prefixes):
            return category
    return "other"


@dataclass
class AccountRecord:
    id: str
    user_id: str
    label: str
    note: str
    username: str
    avatar_url: str
    edition: str
    host: str
    client_id: str
    plan: str
    status: str
    status_reason: str
    cooldown_until: Optional[int]
    concurrency_limit: int
    last_used_at: Optional[int]
    last_refreshed_at: Optional[int]
    last_error: str
    source: str
    created_at: int
    updated_at: int
    token_expires_at: Optional[int] = None
    refresh_expires_at: Optional[int] = None
    has_refresh_token: bool = False
    # 关掉后不再接收模型请求；签到、令牌刷新等维护动作不受影响
    model_requests_enabled: bool = True
    # 所属账号池；空表示未分组
    pool_id: str = ""

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "label": self.label,
            "note": self.note,
            "username": self.username,
            "avatar_url": self.avatar_url,
            "edition": self.edition,
            "host": self.host,
            "client_id": self.client_id,
            "plan": self.plan,
            "status": self.status,
            "status_reason": self.status_reason,
            "cooldown_until": self.cooldown_until,
            "concurrency_limit": self.concurrency_limit,
            "last_used_at": self.last_used_at,
            "last_refreshed_at": self.last_refreshed_at,
            "last_error": self.last_error,
            "source": self.source,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "token_expires_at": self.token_expires_at,
            "refresh_expires_at": self.refresh_expires_at,
            "has_refresh_token": self.has_refresh_token,
            "model_requests_enabled": self.model_requests_enabled,
            "pool_id": self.pool_id,
        }


def _record_from_row(row: sqlite3.Row) -> AccountRecord:
    keys = row.keys()
    return AccountRecord(
        id=row["id"],
        user_id=row["user_id"],
        label=row["label"],
        note=row["note"] if "note" in keys else "",
        username=row["username"],
        avatar_url=row["avatar_url"],
        edition=row["edition"],
        host=row["host"],
        client_id=row["client_id"],
        plan=row["plan"],
        status=row["status"],
        status_reason=row["status_reason"],
        cooldown_until=row["cooldown_until"],
        concurrency_limit=row["concurrency_limit"],
        last_used_at=row["last_used_at"],
        last_refreshed_at=row["last_refreshed_at"],
        last_error=row["last_error"],
        source=row["source"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        token_expires_at=row["token_expires_at"] if "token_expires_at" in keys else None,
        refresh_expires_at=(
            row["refresh_expires_at"] if "refresh_expires_at" in keys else None
        ),
        has_refresh_token=bool(row["has_refresh_token"]) if "has_refresh_token" in keys else False,
            model_requests_enabled=(
                bool(row["model_requests_enabled"])
                if "model_requests_enabled" in keys
                else True
            ),
            pool_id=str(row["pool_id"]) if "pool_id" in keys else "",
        )


class AccountStore:
    def __init__(
        self,
        db: Database,
        secrets: SecretBox,
        default_concurrency: int = 3,
    ) -> None:
        self.db = db
        self.secrets = secrets
        self.default_concurrency = max(1, int(default_concurrency))

    # -- reads ---------------------------------------------------------
    def list(self) -> list[AccountRecord]:
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT a.*, s.token_expires_at, s.refresh_expires_at,
                       CASE WHEN COALESCE(s.refresh_token_enc, '') <> '' THEN 1 ELSE 0 END
                           AS has_refresh_token
                FROM accounts a
                LEFT JOIN account_secrets s ON s.account_id = a.id
                ORDER BY a.sort_order ASC, a.created_at ASC
                """
            ).fetchall()
        return [_record_from_row(row) for row in rows]

    def get(self, account_id: str) -> Optional[AccountRecord]:
        with self.db.read() as conn:
            row = conn.execute(
                """
                SELECT a.*, s.token_expires_at, s.refresh_expires_at,
                       CASE WHEN COALESCE(s.refresh_token_enc, '') <> '' THEN 1 ELSE 0 END
                           AS has_refresh_token
                FROM accounts a
                LEFT JOIN account_secrets s ON s.account_id = a.id
                WHERE a.id = ?
                """,
                (account_id,),
            ).fetchone()
        return _record_from_row(row) if row else None

    def conversation_account(
        self, conversation_key: str, max_age: int = 0
    ) -> Optional[str]:
        if not conversation_key:
            return None
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT account_id, updated_at FROM conversation_accounts "
                "WHERE conversation_key = ?",
                (conversation_key,),
            ).fetchone()
        if not row:
            return None
        if max_age > 0 and now_ts() - int(row["updated_at"]) > max_age:
            self.unbind_conversation_account(conversation_key)
            return None
        return str(row["account_id"])

    def conversation_affinity(
        self, conversation_key: str
    ) -> Optional[tuple[str, int]]:
        """返回绑定的账号和最后活跃时间；没有绑定时返回 None。"""

        if not conversation_key:
            return None
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT account_id, updated_at FROM conversation_accounts "
                "WHERE conversation_key = ?",
                (conversation_key,),
            ).fetchone()
        if not row:
            return None
        return str(row["account_id"]), int(row["updated_at"])

    def conversation_credits(self, conversation_key: str, account_id: str) -> float:
        """这个对话在该账号上已经消耗的积分合计。"""

        if not conversation_key or not account_id:
            return 0.0
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(credits), 0) FROM usage_events "
                "WHERE conversation_key = ? AND account_id = ?",
                (conversation_key, account_id),
            ).fetchone()
        return float(row[0] or 0) if row else 0.0

    def account_credit_balance(self, account_id: str) -> Optional[float]:
        """账号的有效余额；没有记录时返回 None。

        有效余额 = 上次校准的余额 − 校准之后已经结算掉的积分，这样两次刷新
        之间也能及时把耗尽的账号挡在选号之外。
        """

        if not account_id:
            return None
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT balance, COALESCE(spent, 0) AS spent FROM credit_balance "
                "WHERE account_id = ?",
                (account_id,),
            ).fetchone()
        if not row:
            return None
        return round(max(0.0, float(row["balance"]) - float(row["spent"])), 2)

    def add_credit_spent(self, account_id: str, amount: float) -> None:
        """记一笔已结算的消耗：不动校准基准，只累加消费。"""

        if not account_id or amount <= 0:
            return
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE credit_balance SET spent = COALESCE(spent, 0) + ? "
                "WHERE account_id = ?",
                (float(amount), account_id),
            )

    def mark_credits_spent(self, account_id: str) -> None:
        """上游明确报额度不足：把有效余额直接压到 0，等下次校准纠正。"""

        if not account_id:
            return
        with self.db.tx() as conn:
            # 还没有余额记录时也建一行 0 余额，否则闸值会把它当成「没刷过」放行
            conn.execute(
                "INSERT INTO credit_balance(account_id, balance, spent, updated_at) "
                "VALUES(?, 0, 0, ?) ON CONFLICT(account_id) DO UPDATE SET "
                "spent = credit_balance.balance",
                (account_id, now_ts()),
            )

    def expiring_accounts(self, window: int) -> dict[str, int]:
        """账号 -> 最近一个到期时间；只算 window 内会过期且还有剩余额度的包。

        用于选号时优先消耗临期积分：到期越早越该先用掉。
        """

        now = now_ts()
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT account_id, MIN(expire_at) AS expire_at FROM credit_packs "
                "WHERE expire_at > ? AND expire_at <= ? AND remaining > 0 "
                "GROUP BY account_id",
                (now, now + max(0, int(window))),
            ).fetchall()
        return {str(row["account_id"]): int(row["expire_at"]) for row in rows}

    def credit_balances(self) -> dict[str, float]:
        """全部账号的有效余额（校准余额 − 校准后已结算的消耗）。"""

        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT account_id, balance, COALESCE(spent, 0) AS spent "
                "FROM credit_balance"
            ).fetchall()
        return {
            str(row["account_id"]): round(
                max(0.0, float(row["balance"]) - float(row["spent"])), 2
            )
            for row in rows
        }

    def bind_conversation_account(
        self, conversation_key: str, account_id: str, *, purge_before: int = 0
    ) -> None:
        if not conversation_key or not account_id:
            return
        now = now_ts()
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO conversation_accounts(conversation_key, account_id, updated_at) "
                "VALUES(?,?,?) ON CONFLICT(conversation_key) DO UPDATE SET "
                "account_id=excluded.account_id, updated_at=excluded.updated_at",
                (conversation_key, account_id, now),
            )
            if purge_before > 0:
                conn.execute(
                    "DELETE FROM conversation_accounts WHERE updated_at < ?",
                    (purge_before,),
                )

    def unbind_conversation_account(self, conversation_key: str) -> None:
        if not conversation_key:
            return
        with self.db.tx() as conn:
            conn.execute(
                "DELETE FROM conversation_accounts WHERE conversation_key = ?",
                (conversation_key,),
            )

    def get_secrets(self, account_id: str) -> TokenBundle:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM account_secrets WHERE account_id = ?", (account_id,)
            ).fetchone()
        if not row:
            return TokenBundle()
        return TokenBundle(
            token=self.secrets.decrypt(row["token_enc"]),
            refresh_token=self.secrets.decrypt(row["refresh_token_enc"]),
            token_expires_at=row["token_expires_at"],
            refresh_expires_at=row["refresh_expires_at"],
        )

    def get_device(self, account_id: str) -> Optional[DeviceProfile]:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM account_devices WHERE account_id = ?", (account_id,)
            ).fetchone()
        if not row:
            return None
        return DeviceProfile.from_dict({key: row[key] for key in row.keys()})

    def get_device_private_key(self, account_id: str) -> str:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT private_key_enc FROM account_device_keys WHERE account_id = ?",
                (account_id,),
            ).fetchone()
        if not row:
            return ""
        return self.secrets.decrypt(row["private_key_enc"])

    def events(
        self,
        account_id: str,
        limit: int = 100,
        *,
        before: int = 0,
        category: str = "",
    ) -> list[dict[str, Any]]:
        """按分类和游标取日志，倒序返回；category 为空表示全部。"""
        clauses = ["account_id = ?"]
        values: list[Any] = [account_id]
        if before > 0:
            clauses.append("id < ?")
            values.append(int(before))
        if category == "other":
            clauses.append(
                "NOT (" + " OR ".join("event LIKE ?" for _ in EVENT_PREFIXES) + ")"
            )
            values.extend(f"{prefix}%" for prefix in EVENT_PREFIXES)
        elif category:
            prefixes = EVENT_CATEGORIES.get(category)
            if not prefixes:
                return []
            clauses.append(
                "(" + " OR ".join("event LIKE ?" for _ in prefixes) + ")"
            )
            values.extend(f"{prefix}%" for prefix in prefixes)
        values.append(max(1, min(limit, ACCOUNT_EVENT_LIMIT)))
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT id, event, detail, created_at FROM account_events "
                "WHERE " + " AND ".join(clauses) + " ORDER BY id DESC LIMIT ?",
                tuple(values),
            ).fetchall()
        return [dict(row) for row in rows]

    def event_counts(self, account_id: str) -> dict[str, int]:
        """各分类的日志条数，供后台标签页展示。"""
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT event, COUNT(*) AS total FROM account_events "
                "WHERE account_id = ? GROUP BY event",
                (account_id,),
            ).fetchall()
        counts: dict[str, int] = {}
        for row in rows:
            key = event_category(row["event"])
            counts[key] = counts.get(key, 0) + int(row["total"])
        return counts

    # -- writes --------------------------------------------------------
    def add_imported(
        self,
        imported: ImportedAccount,
        *,
        label: str = "",
        actor: str = "system",
        replace_device: bool = False,
    ) -> tuple[AccountRecord, bool]:
        profile = imported.profile
        if not profile.user_id:
            raise ValueError("account has no user id")
        now = now_ts()
        with self.db.tx() as conn:
            existing = conn.execute(
                "SELECT * FROM accounts WHERE user_id = ?", (profile.user_id,)
            ).fetchone()
            if existing:
                account_id = existing["id"]
                fields: dict[str, Any] = {
                    "updated_at": now,
                    "username": profile.username or existing["username"],
                    "avatar_url": profile.avatar_url or existing["avatar_url"],
                    "edition": profile.edition or existing["edition"],
                    "host": profile.host or existing["host"],
                    "client_id": profile.client_id or existing["client_id"],
                    "plan": profile.plan or existing["plan"],
                    "source": profile.source or existing["source"],
                    "last_error": "",
                }
                if label:
                    fields["label"] = label[:120]
                if existing["status"] in {STATUS_RELOGIN, STATUS_COOLDOWN, STATUS_INVALID}:
                    fields["status"] = STATUS_ACTIVE
                    fields["status_reason"] = ""
                    fields["cooldown_until"] = None
                    fields["last_error"] = ""
                assignments = ", ".join(f"{key} = ?" for key in fields)
                conn.execute(
                    f"UPDATE accounts SET {assignments} WHERE id = ?",
                    (*fields.values(), account_id),
                )
                self._write_secrets(conn, account_id, imported.tokens, now)
                # Keep the original device fingerprint when one exists；
                # JSON 导入的真实设备与令牌绑定，重导时覆盖旧指纹。
                device_row = conn.execute(
                    "SELECT account_id FROM account_devices WHERE account_id = ?",
                    (account_id,),
                ).fetchone()
                if replace_device or not device_row:
                    self._write_device(conn, account_id, imported.device, now)
                self._log(conn, account_id, "account_reimported", actor)
                created = False
            else:
                account_id = new_token(18)
                # 新账号追加到列表末尾，不插到已手动排过序的账号前面
                next_order = conn.execute(
                    "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM accounts"
                ).fetchone()[0]
                conn.execute(
                    """
                    INSERT INTO accounts(
                        id, user_id, label, username, avatar_url, edition, host,
                        client_id, plan, status, status_reason, cooldown_until,
                        concurrency_limit, last_used_at, last_refreshed_at,
                        last_error, source, created_at, updated_at, sort_order
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        account_id,
                        profile.user_id,
                        label[:120],
                        profile.username,
                        profile.avatar_url,
                        profile.edition or "cn",
                        profile.host or "https://api.trae.cn",
                        profile.client_id,
                        profile.plan,
                        STATUS_ACTIVE,
                        "",
                        None,
                        self.default_concurrency,
                        None,
                        None,
                        "",
                        profile.source,
                        now,
                        now,
                        next_order,
                    ),
                )
                self._write_secrets(conn, account_id, imported.tokens, now)
                self._write_device(conn, account_id, imported.device, now)
                self._log(conn, account_id, "account_imported", actor)
                created = True
        record = self.get(account_id)
        if record is None:
            raise RuntimeError("account disappeared after write")
        return record, created

    def add_manual(
        self,
        *,
        token: str,
        user_id: str,
        refresh_token: str = "",
        host: str = "https://api.trae.cn",
        client_id: str = "",
        label: str = "",
        username: str = "",
        token_expires_at: Optional[int] = None,
        refresh_expires_at: Optional[int] = None,
        device: DeviceProfile | None = None,
        actor: str = "admin",
    ) -> tuple[AccountRecord, bool]:
        imported = ImportedAccount(
            profile=AccountProfile(
                user_id=user_id,
                username=username,
                host=host,
                client_id=client_id,
                source="manual",
            ),
            tokens=TokenBundle(
                token=token,
                refresh_token=refresh_token,
                token_expires_at=token_expires_at,
                refresh_expires_at=refresh_expires_at,
            ),
            device=normalize_device(device.to_dict() if device else None),
        )
        return self.add_imported(imported, label=label, actor=actor)

    def update_tokens(
        self,
        account_id: str,
        tokens: TokenBundle,
        *,
        username: str = "",
        plan: str = "",
    ) -> None:
        now = now_ts()
        with self.db.tx() as conn:
            # 刷新器自己换到的令牌不改变「令牌是否绑定到本设备」这个事实
            self._write_secrets(conn, account_id, tokens, now, refreshed=True)
            fields = ["last_refreshed_at = ?", "updated_at = ?"]
            values: list[Any] = [now, now]
            if username:
                fields.append("username = ?")
                values.append(username)
            if plan:
                fields.append("plan = ?")
                values.append(plan)
            values.append(account_id)
            conn.execute(
                f"UPDATE accounts SET {', '.join(fields)} WHERE id = ?",
                tuple(values),
            )

    def update_profile(
        self,
        account_id: str,
        *,
        username: str = "",
        avatar_url: str = "",
        plan: str = "",
    ) -> None:
        now = now_ts()
        updates: dict[str, Any] = {"updated_at": now}
        if username:
            updates["username"] = username
        if avatar_url:
            updates["avatar_url"] = avatar_url
        if plan:
            updates["plan"] = plan
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with self.db.tx() as conn:
            conn.execute(
                f"UPDATE accounts SET {assignments} WHERE id = ?",
                (*updates.values(), account_id),
            )

    def set_status(
        self,
        account_id: str,
        status: str,
        reason: str = "",
        *,
        cooldown_until: Optional[int] = None,
        actor: str = "system",
    ) -> None:
        now = now_ts()
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE accounts SET status = ?, status_reason = ?, "
                "cooldown_until = ?, updated_at = ? WHERE id = ?",
                (status, reason, cooldown_until, now, account_id),
            )
            self._log(conn, account_id, f"status_{status}", reason or actor)

    def mark_error(self, account_id: str, message: str) -> None:
        now = now_ts()
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE accounts SET last_error = ?, updated_at = ? WHERE id = ?",
                (message[:1000], now, account_id),
            )

    def set_label(self, account_id: str, label: str) -> None:
        now = now_ts()
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE accounts SET label = ?, updated_at = ? WHERE id = ?",
                (label[:120], now, account_id),
            )

    def set_note(self, account_id: str, note: str) -> None:
        now = now_ts()
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE accounts SET note = ?, updated_at = ? WHERE id = ?",
                (note[:200], now, account_id),
            )

    def set_concurrency(self, account_id: str, value: int) -> None:
        value = max(1, min(int(value), 32))
        now = now_ts()
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE accounts SET concurrency_limit = ?, updated_at = ? WHERE id = ?",
                (value, now, account_id),
            )

    def set_model_requests(self, account_id: str, enabled: bool) -> None:
        now = now_ts()
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE accounts SET model_requests_enabled = ?, updated_at = ? "
                "WHERE id = ?",
                (1 if enabled else 0, now, account_id),
            )

    def set_pool(self, account_id: str, pool_id: str) -> None:
        """把账号放进某个池；pool_id 为空表示移出所有池（未分组）。"""
        now = now_ts()
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE accounts SET pool_id = ?, updated_at = ? WHERE id = ?",
                (str(pool_id or ""), now, account_id),
            )

    def pool_account_ids(self, pool_id: str) -> set[str]:
        """池里的全部账号（不限状态）；可用性由路由在白名单内再筛。"""
        if not pool_id:
            return set()
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT id FROM accounts WHERE pool_id = ?", (pool_id,)
            ).fetchall()
        return {str(row["id"]) for row in rows}

    def clear_pool(self, pool_id: str) -> int:
        """把池里的账号全部移回未分组，返回移动的个数。"""
        now = now_ts()
        with self.db.tx() as conn:
            cursor = conn.execute(
                "UPDATE accounts SET pool_id = '', updated_at = ? WHERE pool_id = ?",
                (now, pool_id),
            )
            return int(cursor.rowcount or 0)

    def set_order(self, account_ids: list[str]) -> list[str]:
        """按给定顺序重排账号，返回实际生效的顺序。

        未知 ID 忽略，调用方没提到的账号（例如刚被其他人导入）按原顺序接在后面。
        """
        with self.db.tx() as conn:
            existing = [
                row["id"]
                for row in conn.execute(
                    "SELECT id FROM accounts ORDER BY sort_order ASC, created_at ASC"
                ).fetchall()
            ]
            known = set(existing)
            wanted = set(account_ids)
            ordered = [account_id for account_id in account_ids if account_id in known]
            ordered += [account_id for account_id in existing if account_id not in wanted]
            for index, account_id in enumerate(ordered):
                conn.execute(
                    "UPDATE accounts SET sort_order = ? WHERE id = ?",
                    (index, account_id),
                )
        return ordered

    def set_device(self, account_id: str, device: DeviceProfile) -> None:
        now = now_ts()
        with self.db.tx() as conn:
            self._write_device(conn, account_id, device, now)

    def delete(self, account_id: str, actor: str = "admin") -> None:
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT user_id FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
            if not row:
                return
            conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            # 刷新接口选择、重试时间、签到设备号代数与冷却时间都按账号存在设置表里
            suffix = ":" + account_id
            for prefix in ("refresh", "checkin"):
                conn.execute(
                    "DELETE FROM settings WHERE key LIKE ? AND substr(key, -?) = ?",
                    (f"{prefix}:%", len(suffix), suffix),
                )
            self._log(conn, None, "account_deleted", f"{account_id}:{row['user_id']} {actor}")

    def log_event(self, account_id: Optional[str], event: str, detail: str = "") -> None:
        with self.db.tx() as conn:
            self._log(conn, account_id, event, detail)

    # -- internals -----------------------------------------------------
    def _write_secrets(
        self,
        conn: sqlite3.Connection,
        account_id: str,
        tokens: TokenBundle,
        now: int,
        *,
        refreshed: bool = False,
    ) -> None:
        if not refreshed:
            # 令牌来自登录或导入：它与设备的关系可能变了，清掉刷新器留下的记录
            conn.execute(
                "DELETE FROM settings WHERE key LIKE 'refresh:%' AND substr(key, -?) = ?",
                (len(":" + account_id), ":" + account_id),
            )
        conn.execute(
            """
            INSERT INTO account_secrets(
                account_id, token_enc, refresh_token_enc, token_expires_at,
                refresh_expires_at, updated_at
            ) VALUES(?,?,?,?,?,?)
            ON CONFLICT(account_id) DO UPDATE SET
                token_enc=excluded.token_enc,
                refresh_token_enc=excluded.refresh_token_enc,
                token_expires_at=excluded.token_expires_at,
                refresh_expires_at=excluded.refresh_expires_at,
                updated_at=excluded.updated_at
            """,
            (
                account_id,
                self.secrets.encrypt(tokens.token),
                self.secrets.encrypt(tokens.refresh_token),
                tokens.token_expires_at,
                tokens.refresh_expires_at,
                now,
            ),
        )

    def _write_device(
        self,
        conn: sqlite3.Connection,
        account_id: str,
        device: DeviceProfile,
        now: int,
    ) -> None:
        conn.execute(
            """
            INSERT INTO account_devices(
                account_id, machine_id, device_id, brand, cpu, device_type,
                os_version, app_version, ide_version, ide_version_code, web_id,
                device_name, device_model, device_manufacturer, cpu_manufacturer,
                cpu_brand, cpu_model, cpu_family, cpu_stepping, cpu_speed,
                cpu_count, memory, os_name, os_release, os_kernel, platform,
                platform_code, device_class, screen_width, screen_height,
                language, public_key, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(account_id) DO UPDATE SET
                machine_id=excluded.machine_id,
                device_id=excluded.device_id,
                brand=excluded.brand,
                cpu=excluded.cpu,
                device_type=excluded.device_type,
                os_version=excluded.os_version,
                app_version=excluded.app_version,
                ide_version=excluded.ide_version,
                ide_version_code=excluded.ide_version_code,
                web_id=excluded.web_id,
                device_name=excluded.device_name,
                device_model=excluded.device_model,
                device_manufacturer=excluded.device_manufacturer,
                cpu_manufacturer=excluded.cpu_manufacturer,
                cpu_brand=excluded.cpu_brand,
                cpu_model=excluded.cpu_model,
                cpu_family=excluded.cpu_family,
                cpu_stepping=excluded.cpu_stepping,
                cpu_speed=excluded.cpu_speed,
                cpu_count=excluded.cpu_count,
                memory=excluded.memory,
                os_name=excluded.os_name,
                os_release=excluded.os_release,
                os_kernel=excluded.os_kernel,
                platform=excluded.platform,
                platform_code=excluded.platform_code,
                device_class=excluded.device_class,
                screen_width=excluded.screen_width,
                screen_height=excluded.screen_height,
                language=excluded.language,
                public_key=excluded.public_key,
                updated_at=excluded.updated_at
            """,
            (
                account_id,
                device.machine_id,
                device.device_id,
                device.brand,
                device.cpu,
                device.device_type,
                device.os_version,
                device.app_version,
                device.ide_version,
                device.ide_version_code,
                device.web_id,
                device.device_name,
                device.device_model,
                device.device_manufacturer,
                device.cpu_manufacturer,
                device.cpu_brand,
                device.cpu_model,
                device.cpu_family,
                device.cpu_stepping,
                device.cpu_speed,
                device.cpu_count,
                device.memory,
                device.os_name,
                device.os_release,
                device.os_kernel,
                device.platform,
                device.platform_code,
                device.device_class,
                device.screen_width,
                device.screen_height,
                device.language,
                device.public_key,
                now,
            ),
        )
        if device.private_key_pem:
            conn.execute(
                """
                INSERT INTO account_device_keys(account_id, private_key_enc, created_at)
                VALUES(?,?,?)
                ON CONFLICT(account_id) DO UPDATE SET
                    private_key_enc=excluded.private_key_enc,
                    created_at=excluded.created_at
                """,
                (
                    account_id,
                    self.secrets.encrypt(device.private_key_pem),
                    now,
                ),
            )

    def _log(
        self,
        conn: sqlite3.Connection,
        account_id: Optional[str],
        event: str,
        detail: str = "",
    ) -> None:
        conn.execute(
            "INSERT INTO account_events(account_id, event, detail, created_at) "
            "VALUES(?,?,?,?)",
            (account_id, event, detail[:2000], now_ts()),
        )
        if account_id:
            # 每个账号只保留最近 ACCOUNT_EVENT_LIMIT 条，避免日志无限增长
            conn.execute(
                "DELETE FROM account_events WHERE account_id = ? AND id <= ("
                "SELECT id FROM account_events WHERE account_id = ? "
                "ORDER BY id DESC LIMIT 1 OFFSET ?)",
                (account_id, account_id, ACCOUNT_EVENT_LIMIT),
            )

    # -- import codes --------------------------------------------------
    def create_import_code(
        self, created_by: str = "admin", ttl: int = 600, pool_id: str = ""
    ) -> tuple[str, int]:
        """签发导入码。``pool_id`` 记在码上：用它进来的账号直接进这个池。"""
        code = "tmimp_" + new_token(24)
        now = now_ts()
        expires_at = now + max(30, int(ttl))
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE import_codes SET used_at = ? WHERE used_at IS NULL",
                (now,),
            )
            conn.execute(
                "INSERT INTO import_codes(code_hash, created_by, created_at, "
                "expires_at, used_at, pool_id) VALUES(?,?,?,?,NULL,?)",
                (hash_token(code), created_by, now, expires_at, pool_id),
            )
            conn.execute(
                "DELETE FROM import_codes WHERE expires_at < ?", (now - 86400,)
            )
        return code, expires_at

    def import_code_pool(self, code: str) -> str:
        """导入码指定的账号池；没有或码不存在时为空。"""
        if not code:
            return ""
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT pool_id FROM import_codes WHERE code_hash = ?",
                (hash_token(code),),
            ).fetchone()
        return str(row["pool_id"] or "") if row else ""

    def consume_import_code(self, code: str) -> bool:
        if not code:
            return False
        now = now_ts()
        with self.db.tx() as conn:
            cursor = conn.execute(
                "UPDATE import_codes SET used_at = ? "
                "WHERE code_hash = ? AND used_at IS NULL AND expires_at > ?",
                (now, hash_token(code), now),
            )
            return cursor.rowcount == 1

    def validate_import_code(self, code: str) -> bool:
        return self.check_import_code(code) is not None

    def check_import_code(self, code: str) -> Optional[int]:
        if not code:
            return None
        now = now_ts()
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT expires_at FROM import_codes WHERE code_hash = ? "
                "AND used_at IS NULL AND expires_at > ?",
                (hash_token(code), now),
            ).fetchone()
        return int(row["expires_at"]) if row else None
