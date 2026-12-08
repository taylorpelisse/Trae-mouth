"""按会话保存历史图片的上传编号，供 view_image 按需回灌。"""

from __future__ import annotations

import time
from typing import Any


class ImageHistoryStore:
    """conversation_key → 按顺序排列的图片引用。"""

    def __init__(self, db: Any) -> None:
        self.db = db

    def append(self, key: str, images: list[tuple[str, str]]) -> list[int]:
        """追加本轮图片，返回分配到的序号；空输入直接返回空列表。

        同一会话里已经存在的图片编号不重复追加：同一张图跨轮重发时只会
        复用原序号，避免序号膨胀、view_image 对不上。
        """

        if not key or not images:
            return []
        now = int(time.time())
        seqs: list[int] = []
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT MAX(seq) AS top FROM conversation_images WHERE conversation_key = ?",
                (key,),
            ).fetchone()
            seq = int(row["top"] or 0) if row else 0
            existing = {
                str(item["image_id"])
                for item in conn.execute(
                    "SELECT image_id FROM conversation_images WHERE conversation_key = ?",
                    (key,),
                ).fetchall()
            }
            for image_id, media_type in images:
                if not image_id or image_id in existing:
                    continue
                seq += 1
                conn.execute(
                    "INSERT INTO conversation_images(conversation_key, seq, image_id, "
                    "media_type, created_at) VALUES (?,?,?,?,?)",
                    (key, seq, image_id, media_type or "image/png", now),
                )
                existing.add(image_id)
                seqs.append(seq)
        return seqs

    def list(self, key: str, ttl: int = 0) -> list[dict[str, Any]]:
        if not key:
            return []
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT seq, image_id, media_type, created_at FROM conversation_images "
                "WHERE conversation_key = ? ORDER BY seq",
                (key,),
            ).fetchall()
        if not rows:
            return []
        if ttl > 0:
            newest = max(int(row["created_at"] or 0) for row in rows)
            if newest < int(time.time()) - ttl:
                # 太久没用：当作新会话，清掉引用，避免旧图被继承
                self.clear(key)
                return []
        return [
            {
                "seq": int(row["seq"]),
                "image_id": str(row["image_id"]),
                "media_type": str(row["media_type"]),
            }
            for row in rows
        ]

    def get(self, key: str, seq: int) -> dict[str, Any] | None:
        for item in self.list(key):
            if item["seq"] == seq:
                return item
        return None

    def clear(self, key: str) -> None:
        if not key:
            return
        with self.db.tx() as conn:
            conn.execute(
                "DELETE FROM conversation_images WHERE conversation_key = ?", (key,)
            )

    def prune(self, ttl: int = 7 * 86400) -> None:
        cutoff = int(time.time()) - max(0, ttl)
        with self.db.tx() as conn:
            conn.execute(
                "DELETE FROM conversation_images WHERE created_at < ?", (cutoff,)
            )
