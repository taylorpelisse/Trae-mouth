from __future__ import annotations

import json

from app.config import Config
from app.tool_result_store import ToolResultStore


def test_tool_result_store_reads_chunks_by_offset_and_limit() -> None:
    store = ToolResultStore(max_entries=2, max_bytes=1024 * 1024, ttl=3600)
    text = "A" * 100 + "MIDDLE" + "B" * 200
    store.put("call_1", text)
    first = store.read_chunk("call_1", offset=0, limit=50)
    assert "全文 306 字符" in first
    assert "下一次 offset=50" in first
    middle = store.read_chunk("call_1", offset=100, limit=20)
    assert "MIDDLE" in middle
    assert store.get("call_1") == text
    assert "没有找到" in store.read_chunk("missing")
    # 超长单次请求被限制在上限内
    huge = "中" * 20000
    store.put("call_cjk", huge)
    chunk = store.read_chunk("call_cjk", offset=0, limit=999999)
    assert len(chunk.encode("utf-8")) <= 12500


def test_tool_result_store_prunes_entries_and_expires() -> None:
    store = ToolResultStore(max_entries=2, max_bytes=1024 * 1024, ttl=1)
    store.put("a", "1")
    store.put("b", "2")
    store.put("c", "3")
    assert store.get("a") is None
    assert store.get("b") == "2"
    assert store.get("c") == "3"
    # 超过 TTL 后读取视为不存在
    store._entries["b"] = (0, "2", 1)
    assert store.get("b") is None


def test_native_history_ratio_defaults_to_full_context() -> None:
    assert Config.__dataclass_fields__["native_history_ratio"].default == 1.0
    assert Config.__dataclass_fields__["text_history_ratio"].default == 0.875


def test_v3_commit_marks_truncation_and_points_to_reader() -> None:
    from app.upstream import native_agent

    body = native_agent.build_commit_body(
        conversation_id="c1",
        task_id="t1",
        request_seq=2,
        pending=[{"id": "call_big", "name": "read_file", "agent_run_id": "r1"}],
        contents={"call_big": "HEAD" + "x" * 30000 + "TAIL"},
        user_id="u",
        device_id="d",
    )
    result = body["toolcall_results"][0]
    assert result["is_truncated"] is True
    text = json.loads(result["toolcall_resp"])["content"][0]["text"]
    assert native_agent.READ_TOOL_RESULT_NAME in text
    assert "call_big" in text
    assert len(text.encode("utf-8")) <= native_agent.TOOL_RESULT_LIMIT_BYTES
    small = native_agent.build_commit_body(
        conversation_id="c1",
        task_id="t1",
        request_seq=2,
        pending=[{"id": "call_small", "name": "read_file", "agent_run_id": "r1"}],
        contents={"call_small": "ok"},
        user_id="u",
        device_id="d",
    )
    assert small["toolcall_results"][0]["is_truncated"] is False


def test_stream_payload_event_breaks_initial_buffer() -> None:
    from app.upstream import native_agent

    assert native_agent._is_stream_payload({"event": "thought"})
    assert native_agent._is_stream_payload({"event": "tool_call"})
    assert native_agent._is_stream_payload({"event": "error"})
    assert not native_agent._is_stream_payload({"event": "task_created"})
    assert not native_agent._is_stream_payload({"event": "model_config"})
