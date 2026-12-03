"""管理面访问令牌：给脚本 / CI / 外部面板调用 `/admin/api/*`。

与下游 `api_keys` 刻意分开：

- `tma_` 只授权管理面，不参与 `/v1/*` 模型调用；
- 明文只在创建时返回一次，库里只存 SHA-256；
- 按 prefix 定位候选行，再用常量时间比较哈希；
- `readonly` 只能 GET，`admin` 才能调用一般写接口；
- 创建/停用/删除令牌本身只允许浏览器会话。
"""

from __future__ import annotations

import secrets
from typing import Any, Optional

from .db import Database
from .security import hash_token, new_token, now_ts

TOKEN_PREFIX = "tma_"
SCOPES = ("readonly", "admin")
LAST_USED_THROTTLE = 60


def normalize_scope(value: Any) -> str:
    scope = str(value or "").strip().lower()
    return scope if scope in SCOPES else "readonly"


def scope_to_role(scope: Any) -> str:
    return "admin" if normalize_scope(scope) == "admin" else "viewer"


def _row_to_dict(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "name": str(row["name"]),
        "prefix": str(row["prefix"]),
        "scope": normalize_scope(row["scope"]),
        "enabled": bool(row["enabled"]),
        "expires_at": int(row["expires_at"]) if row["expires_at"] else None,
        "created_at": int(row["created_at"]),
        "created_by": str(row["created_by"] or ""),
        "last_used_at": int(row["last_used_at"]) if row["last_used_at"] else None,
        "last_used_ip": str(row["last_used_ip"] or ""),
    }


class AdminTokenStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def list(self) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM admin_tokens ORDER BY id DESC"
            ).fetchall()
        return [_row_to_dict(row) for row in rows]

    def get(self, token_id: int) -> Optional[dict[str, Any]]:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM admin_tokens WHERE id = ?", (int(token_id),)
            ).fetchone()
        return _row_to_dict(row) if row else None

    def create(
        self,
        *,
        name: str,
        scope: str = "readonly",
        expires_at: Optional[int] = None,
        created_by: str = "",
    ) -> dict[str, Any]:
        token = TOKEN_PREFIX + new_token(32)
        now = now_ts()
        with self.db.tx() as conn:
            cursor = conn.execute(
                "INSERT INTO admin_tokens(name, token_hash, prefix, scope, enabled, "
                "expires_at, created_at, created_by) VALUES(?,?,?,?,1,?,?,?)",
                (
                    str(name).strip()[:64],
                    hash_token(token),
                    token[:12],
                    normalize_scope(scope),
                    int(expires_at) if expires_at else None,
                    now,
                    str(created_by or "")[:64],
                ),
            )
            token_id = int(cursor.lastrowid)
        record = self.get(token_id)
        if record is None:
            raise RuntimeError("admin token insert failed")
        record["token"] = token
        return record

    def update(
        self, token_id: int, fields: dict[str, Any]
    ) -> Optional[dict[str, Any]]:
        allowed = {"name", "scope", "enabled", "expires_at"}
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return self.get(token_id)
        if "name" in updates:
            updates["name"] = str(updates["name"]).strip()[:64]
        if "scope" in updates:
            updates["scope"] = normalize_scope(updates["scope"])
        if "enabled" in updates:
            updates["enabled"] = 1 if updates["enabled"] else 0
        if "expires_at" in updates:
            updates["expires_at"] = (
                int(updates["expires_at"]) if updates["expires_at"] else None
            )
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with self.db.tx() as conn:
            cursor = conn.execute(
                f"UPDATE admin_tokens SET {assignments} WHERE id = ?",
                (*updates.values(), int(token_id)),
            )
            if not cursor.rowcount:
                return None
        return self.get(token_id)

    def delete(self, token_id: int) -> bool:
        with self.db.tx() as conn:
            cursor = conn.execute(
                "DELETE FROM admin_tokens WHERE id = ?", (int(token_id),)
            )
            return bool(cursor.rowcount)

    def resolve(self, token: Any) -> Optional[dict[str, Any]]:
        if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
            return None
        digest = hash_token(token)
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM admin_tokens WHERE prefix = ?", (token[:12],)
            ).fetchall()
        for row in rows:
            if secrets.compare_digest(str(row["token_hash"]), digest):
                return _row_to_dict(row)
        return None

    @staticmethod
    def usable(record: dict[str, Any]) -> bool:
        if not record.get("enabled"):
            return False
        expires = record.get("expires_at")
        return not expires or int(expires) > now_ts()

    def touch(self, token_id: int, ip: str) -> None:
        try:
            now = now_ts()
            with self.db.read() as conn:
                row = conn.execute(
                    "SELECT last_used_at FROM admin_tokens WHERE id = ?",
                    (int(token_id),),
                ).fetchone()
            if row and row["last_used_at"]:
                if now - int(row["last_used_at"]) < LAST_USED_THROTTLE:
                    return
            with self.db.tx() as conn:
                conn.execute(
                    "UPDATE admin_tokens SET last_used_at = ?, last_used_ip = ? "
                    "WHERE id = ?",
                    (now, str(ip or "")[:64], int(token_id)),
                )
        except Exception:  # noqa: BLE001
            pass
