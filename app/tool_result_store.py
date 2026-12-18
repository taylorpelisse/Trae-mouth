"""网关内部缓存被截断的 V3 工具结果，供 read_tool_result 分段读取。"""

from __future__ import annotations

import time
from collections import OrderedDict

READ_TOOL_RESULT_NAME = "read_tool_result"
_CHUNK_MAX_CHARS = 4000
_CHUNK_MAX_BYTES = 12000


class ToolResultStore:
    """按 tool_call_id 保存完整工具结果，带 TTL 和容量上限。"""

    def __init__(
        self,
        *,
        max_entries: int = 64,
        max_bytes: int = 32 * 1024 * 1024,
        ttl: int = 24 * 3600,
    ) -> None:
        self.max_entries = max(1, int(max_entries))
        self.max_bytes = max(1024, int(max_bytes))
        self.ttl = max(0, int(ttl))
        self._entries: OrderedDict[str, tuple[float, str, int]] = OrderedDict()
        self._total_bytes = 0

    def _drop(self, call_id: str) -> None:
        entry = self._entries.pop(call_id, None)
        if entry is not None:
            self._total_bytes -= entry[2]

    def _prune(self, now: float) -> None:
        if self.ttl > 0:
            cutoff = now - self.ttl
            stale = [key for key, value in self._entries.items() if value[0] < cutoff]
            for key in stale:
                self._drop(key)
        while self._entries and (
            len(self._entries) > self.max_entries
            or self._total_bytes > self.max_bytes
        ):
            oldest = next(iter(self._entries))
            self._drop(oldest)

    def put(self, call_id: str, text: str) -> None:
        if not call_id or not isinstance(text, str) or not text:
            return
        size = len(text.encode("utf-8"))
        if size > self.max_bytes:
            return
        now = time.time()
        self._drop(call_id)
        self._entries[call_id] = (now, text, size)
        self._total_bytes += size
        self._entries.move_to_end(call_id)
        self._prune(now)

    def get(self, call_id: str) -> str | None:
        entry = self._entries.get(call_id)
        if entry is None:
            return None
        now = time.time()
        if self.ttl > 0 and entry[0] < now - self.ttl:
            self._drop(call_id)
            return None
        self._entries.move_to_end(call_id)
        return entry[1]

    def read_chunk(
        self,
        call_id: str,
        *,
        offset: int = 0,
        limit: int = _CHUNK_MAX_CHARS,
    ) -> str:
        text = self.get(call_id)
        if text is None:
            return (
                f"没有找到工具调用 {call_id} 的缓存结果（可能已过期或被清理），"
                "请重新执行原工具调用获取所需内容。"
            )
        total = len(text)
        try:
            start = max(0, min(int(offset or 0), total))
        except (TypeError, ValueError):
            start = 0
        try:
            wanted = max(1, min(int(limit or _CHUNK_MAX_CHARS), _CHUNK_MAX_CHARS))
        except (TypeError, ValueError):
            wanted = _CHUNK_MAX_CHARS
        chunk = text[start : start + wanted]
        while chunk and len(chunk.encode("utf-8")) > _CHUNK_MAX_BYTES:
            chunk = chunk[: max(1, len(chunk) - 1)]
        end = start + len(chunk)
        header = (
            f"[工具结果 {call_id} 全文 {total} 字符，"
            f"本次 offset={start} 返回 {len(chunk)} 字符]\n"
        )
        if end < total:
            footer = f"\n[还有 {total - end} 字符未读，下一次 offset={end}]"
        else:
            footer = "\n[已读到结尾]"
        return header + chunk + footer
