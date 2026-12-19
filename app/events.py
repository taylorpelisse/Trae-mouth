from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any


class EventBus:
    """Small in-process fan-out for admin UI live updates.

    多 worker 模式下传入 db：事件写入 bus_events 表，各 worker 的 SSE 端点
    按自增 id 轮询，保证管理台连到任意 worker 都能收到全部事件。
    """

    # 表里最多保留的事件数，超出后清理最旧的
    MAX_EVENTS = 1000

    def __init__(self, db: Any = None) -> None:
        self.db = db
        self._queues: set[asyncio.Queue] = set()
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue()
        with self._lock:
            self._queues.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        with self._lock:
            self._queues.discard(queue)

    def publish(self, event: dict[str, Any]) -> None:
        if self.db is not None:
            try:
                payload = json.dumps(event, ensure_ascii=False)
                now = int(time.time())
                with self.db.tx() as conn:
                    conn.execute(
                        "INSERT INTO bus_events(payload, created_at) VALUES(?,?)",
                        (payload, now),
                    )
                    conn.execute(
                        "DELETE FROM bus_events WHERE id <= "
                        "(SELECT COALESCE(MAX(id), 0) - ? FROM bus_events)",
                        (self.MAX_EVENTS,),
                    )
            except Exception:
                return
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        with self._lock:
            queues = list(self._queues)
        for queue in queues:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, event)
            except RuntimeError:
                continue

    def latest_id(self) -> int:
        if self.db is None:
            return 0
        try:
            with self.db.read() as conn:
                row = conn.execute(
                    "SELECT COALESCE(MAX(id), 0) AS n FROM bus_events"
                ).fetchone()
            return int(row["n"] or 0) if row else 0
        except Exception:
            return 0

    def events_after(
        self, last_id: int, limit: int = 200
    ) -> list[tuple[int, dict[str, Any]]]:
        if self.db is None:
            return []
        try:
            with self.db.read() as conn:
                rows = conn.execute(
                    "SELECT id, payload FROM bus_events WHERE id > ? "
                    "ORDER BY id ASC LIMIT ?",
                    (int(last_id), max(1, min(1000, int(limit)))),
                ).fetchall()
        except Exception:
            return []
        result: list[tuple[int, dict[str, Any]]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict):
                result.append((int(row["id"]), payload))
        return result
