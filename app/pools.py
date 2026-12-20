from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from .db import Database
from .security import new_token, now_ts

POOL_NAME_LIMIT = 40


@dataclass
class PoolRecord:
    id: str
    name: str
    note: str
    sort_order: int
    created_at: int
    updated_at: int
    # 是否参与每日自动签到，默认参与
    checkin_enabled: bool = True

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "note": self.note,
            "sort_order": self.sort_order,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "checkin_enabled": self.checkin_enabled,
        }


def _record_from_row(row: Any) -> PoolRecord:
    return PoolRecord(
        id=str(row["id"]),
        name=str(row["name"]),
        note=str(row["note"]),
        sort_order=int(row["sort_order"]),
        created_at=int(row["created_at"]),
        updated_at=int(row["updated_at"]),
        checkin_enabled=bool(row["checkin_enabled"]),
    )


class PoolStore:
    """账号池：账号的命名分组，一个账号最多属于一个池。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def list(self) -> list[PoolRecord]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM account_pools ORDER BY sort_order ASC, created_at ASC"
            ).fetchall()
        return [_record_from_row(row) for row in rows]

    def get(self, pool_id: str) -> Optional[PoolRecord]:
        if not pool_id:
            return None
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM account_pools WHERE id = ?", (pool_id,)
            ).fetchone()
        return _record_from_row(row) if row else None

    def create(self, *, name: str, note: str = "") -> PoolRecord:
        name = str(name).strip()[:POOL_NAME_LIMIT]
        if not name:
            raise ValueError("账号池名称不能为空")
        now = now_ts()
        pool_id = "pool_" + new_token(8)
        with self.db.tx() as conn:
            if conn.execute(
                "SELECT 1 FROM account_pools WHERE name = ?", (name,)
            ).fetchone():
                raise ValueError("账号池名称已存在")
            # 新池追加到列表末尾
            next_order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM account_pools"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO account_pools(id, name, note, sort_order, created_at, "
                "updated_at) VALUES(?,?,?,?,?,?)",
                (pool_id, name, str(note).strip()[:200], next_order, now, now),
            )
        record = self.get(pool_id)
        if record is None:
            raise RuntimeError("account pool insert failed")
        return record

    def update(self, pool_id: str, fields: dict[str, Any]) -> Optional[PoolRecord]:
        updates = {
            key: value
            for key, value in fields.items()
            if key in {"name", "note", "checkin_enabled"}
        }
        if updates:
            if "name" in updates:
                updates["name"] = str(updates["name"]).strip()[:POOL_NAME_LIMIT]
            if "note" in updates:
                updates["note"] = str(updates["note"]).strip()[:200]
            if "checkin_enabled" in updates:
                updates["checkin_enabled"] = 1 if updates["checkin_enabled"] else 0
            updates["updated_at"] = now_ts()
            assignments = ", ".join(f"{key} = ?" for key in updates)
            with self.db.tx() as conn:
                if "name" in updates:
                    if not updates["name"]:
                        raise ValueError("账号池名称不能为空")
                    if conn.execute(
                        "SELECT 1 FROM account_pools WHERE name = ? AND id <> ?",
                        (updates["name"], pool_id),
                    ).fetchone():
                        raise ValueError("账号池名称已存在")
                conn.execute(
                    f"UPDATE account_pools SET {assignments} WHERE id = ?",
                    (*updates.values(), pool_id),
                )
        return self.get(pool_id)

    def delete(self, pool_id: str) -> None:
        with self.db.tx() as conn:
            conn.execute("DELETE FROM account_pools WHERE id = ?", (pool_id,))

    def key_usage(self, pool_id: str) -> int:
        """还在用这个池的密钥数；不为 0 时不能删池，否则这些密钥会落到全部账号上。"""
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM api_keys WHERE pool_id = ?", (pool_id,)
            ).fetchone()
        return int(row[0]) if row else 0
