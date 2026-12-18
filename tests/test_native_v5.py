from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.api.openai_routes import OpenAIStreamTranslator
from app.upstream import native_agent, native_v5


def _collect(agen):
    async def run():
        return [event async for event in agen]

    return asyncio.run(run())


def _run_writer(deltas):
    merged = {}
    writer = native_v5.IncrementalParamsWriter()
    chunks: list[str] = []
    for delta in deltas:
        native_v5._merge_json(merged, delta)
        params = delta.get("params")
        if isinstance(params, dict):
            chunks.extend(writer.apply(params))
    chunks.extend(writer.finish())
    return merged["params"], "".join(chunks), chunks


def test_incremental_writer_streams_string_appends() -> None:
    deltas = [
        {"toolName": "mcp_local_write_file"},
        {"params": {"path": "notes/"}},
        {"params": {"content": "line one\n", "path": "hello.txt"}},
        {"params": {"append": False, "content": "line two\nline three"}},
    ]
    merged, text, chunks = _run_writer(deltas)
    assert json.loads(text) == merged
    assert merged == {
        "path": "notes/hello.txt",
        "content": "line one\nline two\nline three",
        "append": False,
    }
    assert len(chunks) > 2


def test_incremental_writer_nested_objects_and_arrays() -> None:
    deltas = [
        {"params": {"a": "x"}},
        {"params": {"a": "y", "b": {"c": "1"}}},
        {"params": {"b": {"c": "2", "d": ["p"]}}},
        {"params": {"b": {"d": ["", "q"]}}},
    ]
    merged, text, _chunks = _run_writer(deltas)
    assert json.loads(text) == merged
    assert merged == {"a": "xy", "b": {"c": "12", "d": ["p", "q"]}}


def test_incremental_writer_swaps_empty_string_placeholder_for_numbers() -> None:
    # 上游对数值/布尔字段常先发空串占位，随后再给真实值。
    deltas = [
        {"params": {"items": [{"name": "可用性", "score": ""}]}},
        {"params": {"items": [{"score": 98, "tags": ["可用性"]}]}},
        {"params": {"items": [{}, {"name": "延迟", "score": ""}]}},
        {"params": {"items": [{}, {"score": 88, "done": ""}]}},
        {"params": {"items": [{}, {"done": True}], "meta": {"version": ""}}},
        {"params": {"meta": {"version": 2}}},
    ]
    merged, text, _chunks = _run_writer(deltas)
    assert json.loads(text) == merged
    assert merged == {
        "items": [
            {"name": "可用性", "score": 98, "tags": ["可用性"]},
            {"name": "延迟", "score": 88, "done": True},
        ],
        "meta": {"version": 2},
    }


def test_incremental_writer_keeps_unused_empty_string_placeholder() -> None:
    deltas = [
        {"params": {"score": ""}},
        {"params": {"other": "x"}},
    ]
    merged, text, _chunks = _run_writer(deltas)
    assert json.loads(text) == merged
    assert merged == {"score": "", "other": "x"}


def test_build_v5_body_fields() -> None:
    entries = [
        {
            "name": "get_weather",
            "description": "Get weather",
            "input_schema": "{}",
        }
    ]
    turn = native_v5.native_agent.NativeTurn(
        conversation_id="c1",
        agent_run_id="r1",
        protocol="v5",
        user_message_id="m1",
    )
    body = native_v5.build_new_body(
        {"config_name": "deepseek-v4.1-flash-1214"},
        entries,
        prompt="hello",
        turn=turn,
        effort="high",
    )
    assert body["history_id_list"] == []
    sent_prompt = body["input"]["user_message"]["messages"][0]["text_content"]
    assert sent_prompt.startswith("hello")
    assert "ToolSearch" in sent_prompt and "DeferExecuteTool" in sent_prompt
    assert body["turn"] == {
        "user_message_id": "m1",
        "conversation_id": "c1",
        "agent_run_id": "r1",
    }
    agent = body["run_context"]["agent"]
    assert agent["model_name"] == "deepseek-v4.1-flash-1214"
    assert agent["mode_type"] == 2
    caps = body["run_context"]["capabilities"]
    assert caps["available_tool_list"] == ["DeferExecuteTool", "ToolSearch"]
    assert caps["mcp_tool_names"] == {"local": ["get_weather"]}
    assert caps["mcp_tools"][0]["server_name"] == "local"
    assert body["options"] == {"reasoning_effort_level": "high"}


def test_v5_tool_protocol_rule_is_appended_once() -> None:
    entry = [{"name": "Bash", "description": "", "input_schema": "{}"}]
    assert native_v5.prompt_with_tool_rules("plain", []) == "plain"
    once = native_v5.prompt_with_tool_rules("plain", entry)
    assert once.startswith("plain")
    assert "V5 Tool Calling Protocol" in once
    assert "Never directly emit a client tool call" in once
    assert native_v5.prompt_with_tool_rules(once, entry) == once


def test_native_v5_disabled_by_default() -> None:
    from app.config import Config

    assert Config.__dataclass_fields__["native_v5"].default is False


def test_openai_route_does_not_accept_client_v5_overrides() -> None:
    from app.api import openai_routes

    assert not hasattr(openai_routes, "_v5_split_extra")
    assert not hasattr(openai_routes, "_v5_extra")


def test_native_session_store_persists_v5_state(tmp_path) -> None:
    from app.db import Database

    db = Database(tmp_path / "v5.db")
    db.migrate()
    store = native_v5.native_agent.NativeSessionStore(db)
    store.save(
        native_v5.native_agent.NativeSession(
            conversation_key="k",
            conversation_id="c1",
            agent_run_id="r1",
            account_id="a1",
            pending=[{"id": "call_1", "name": "get_weather", "arguments": "{}"}],
            protocol="v5",
            context_id="ctx_1",
            user_message_id="m1",
            history_ids=["h1", "h2"],
            histories=[{"history_id": "h1", "messages": "{}"}],
            auto_results=[
                {"tool_call_id": "call_0", "tool_name": "DeferExecuteTool"}
            ],
            after_compaction=True,
        )
    )
    saved = store.get("k", "c1")
    assert saved is not None
    assert saved.protocol == "v5"
    assert saved.context_id == "ctx_1"
    assert saved.user_message_id == "m1"
    assert saved.history_ids == ["h1", "h2"]
    assert saved.histories == [{"history_id": "h1", "messages": "{}"}]
    assert saved.auto_results == [
        {"tool_call_id": "call_0", "tool_name": "DeferExecuteTool"}
    ]
    assert saved.after_compaction is True
    assert saved.pending[0]["id"] == "call_1"


def test_adapt_v5_compaction_required_flow(monkeypatch) -> None:
    calls = []

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        calls.append((path, json.loads(json.dumps(body))))
        index = len(calls) - 1
        if path == native_v5.GENERATE_PATH and index == 0:
            yield {"event": "context_config", "data": {"context_id": "ctx_1"}}
            yield {
                "event": "request_completion",
                "data": {
                    "status": "compaction_required",
                    "compact_history_ids": ["h1", "h2"],
                    "compact_prompt_intent": {},
                },
            }
        elif path == native_v5.COMPACT_PATH:
            yield {
                "event": "compaction",
                "data": {
                    "updates": [
                        {"history_id": "h2", "summary": "{}", "token_usage": 1}
                    ]
                },
            }
            yield {"event": "compact_finish", "data": {"compact_id": "c1"}}
            yield {
                "event": "request_completion",
                "data": {"status": "completed", "finish_reason": "stop"},
            }
        else:
            yield {"event": "context_config", "data": {"context_id": "ctx_1"}}
            yield {"event": "output_text_delta", "data": {"delta": "ok"}}
            yield {
                "event": "request_completion",
                "data": {"status": "completed", "finish_reason": "stop"},
            }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    turn = native_agent.NativeTurn(
        conversation_id="c1", agent_run_id="r1", protocol="v5", user_message_id="m1"
    )
    body = {
        "history_id_list": [],
        "input": {"user_message": {"messages": [{"type": "text", "text_content": "hi"}]}},
        "run_context": {},
    }
    events = _collect(native_v5.adapt_v5(object(), "t", "u", None, turn, body, {}))
    assert [path for path, _ in calls] == [
        native_v5.GENERATE_PATH,
        native_v5.COMPACT_PATH,
        native_v5.GENERATE_PATH,
    ]
    compact_body = calls[1][1]
    assert compact_body["history_id_list"] == ["h1", "h2"]
    assert compact_body["prompt_source"]["history_id_list"] == ["h1", "h2"]
    retry_body = calls[2][1]
    assert retry_body["after_compaction"] is True
    assert retry_body["history_id_list"] == ["h1", "h2"]
    assert retry_body["context_id"] == "ctx_1"
    assert turn.after_compaction is True
    assert [e["event"] for e in events if e["event"] == "text_delta"] == ["text_delta"]
    assert events[-1]["event"] == "done"


def test_adapt_v5_history_required_uses_inline_histories(monkeypatch) -> None:
    calls = []
    history = {"history_id": "h1", "messages": "{}"}

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        calls.append(json.loads(json.dumps(body)))
        if len(calls) == 1:
            yield {"event": "missing_history", "data": {"history_ids": ["h1"]}}
            yield {
                "event": "request_completion",
                "data": {"status": "history_required"},
            }
        else:
            yield {"event": "output_text_delta", "data": {"delta": "ok"}}
            yield {
                "event": "request_completion",
                "data": {"status": "completed", "finish_reason": "stop"},
            }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    turn = native_agent.NativeTurn(
        conversation_id="c1",
        agent_run_id="r1",
        protocol="v5",
        user_message_id="m1",
        history_ids=["h1"],
        histories=[history],
    )
    body = {
        "history_id_list": ["h1"],
        "input": {"user_message": {"messages": [{"type": "text", "text_content": "hi"}]}},
        "run_context": {},
    }
    events = _collect(native_v5.adapt_v5(object(), "t", "u", None, turn, body, {}))
    assert len(calls) == 2
    assert calls[1]["histories"] == [history]
    assert events[-1]["event"] == "done"


def test_adapt_v5_internal_auto_tool_is_hidden(monkeypatch) -> None:
    calls = []
    auto_calls = []

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        calls.append(json.loads(json.dumps(body)))
        if len(calls) == 1:
            yield {"event": "context_config", "data": {"context_id": "ctx_1"}}
            yield {
                "event": "tool_call_delta",
                "data": {
                    "index": 0,
                    "tool_call_id": "call_1",
                    "tool_name": "DeferExecuteTool",
                    "arguments_delta": '{"toolName":"mcp_local_view_image"}',
                    "execution_target": "harness",
                },
            }
            yield {
                "event": "tool_call_delta",
                "data": {
                    "index": 0,
                    "tool_call_id": "call_1",
                    "tool_name": "DeferExecuteTool",
                    "arguments_delta": '{"params":{"index":0}}',
                    "execution_target": "harness",
                },
            }
            yield {
                "event": "tool_call_done",
                "data": {"index": 0, "tool_call_id": "call_1", "status": "completed"},
            }
            yield {
                "event": "request_completion",
                "data": {"status": "completed", "finish_reason": "tool_calls"},
            }
        else:
            yield {"event": "output_text_delta", "data": {"delta": "seen"}}
            yield {
                "event": "request_completion",
                "data": {"status": "completed", "finish_reason": "stop"},
            }

    def auto_tool(item, args):
        auto_calls.append((item, args))
        result = native_v5.tool_result_entry(item["id"], item["v5_name"], "ok")
        result["images"] = [{"url": "img_1", "media_type": "image/png"}]
        return result

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    turn = native_agent.NativeTurn(
        conversation_id="c1", agent_run_id="r1", protocol="v5", user_message_id="m1"
    )
    body = {
        "history_id_list": [],
        "input": {"user_message": {"messages": [{"type": "text", "text_content": "hi"}]}},
        "run_context": {},
    }
    back_map = {"mcp_local_view_image": "view_image"}
    events = _collect(
        native_v5.adapt_v5(
            object(),
            "t",
            "u",
            None,
            turn,
            body,
            back_map,
            auto_tool=auto_tool,
            internal_tools={"view_image"},
        )
    )
    assert auto_calls
    assert not [e for e in events if e["event"].startswith("tool_call")]
    assert calls[1]["input"]["tool_results"]["results"][0]["images"] == [
        {"url": "img_1", "media_type": "image/png"}
    ]
    assert turn.pending == []
    assert events[-1]["event"] == "done"


def test_adapt_v5_output_length_continuation(monkeypatch) -> None:
    calls = []

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        calls.append(json.loads(json.dumps(body)))
        if len(calls) == 1:
            yield {"event": "context_config", "data": {"context_id": "ctx_1"}}
            yield {
                "event": "error",
                "data": {
                    "code": 9001,
                    "message": "output length",
                    "source_request_id": "src_1",
                    "output_length": {"partial_history_id": "part_1"},
                },
            }
        else:
            yield {"event": "output_text_delta", "data": {"delta": "done"}}
            yield {
                "event": "request_completion",
                "data": {"status": "completed", "finish_reason": "stop"},
            }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    turn = native_agent.NativeTurn(
        conversation_id="c1",
        agent_run_id="r1",
        protocol="v5",
        user_message_id="m1",
        after_compaction=True,
    )
    body = {
        "history_id_list": [],
        "input": {"user_message": {"messages": [{"type": "text", "text_content": "hi"}]}},
        "run_context": {},
    }
    events = _collect(native_v5.adapt_v5(object(), "t", "u", None, turn, body, {}))
    assert len(calls) == 2
    assert calls[1]["input"]["output_length_continuation"] == {
        "source_request_id": "src_1",
        "partial_history_id": "part_1",
    }
    assert calls[1]["after_compaction"] is True
    assert events[-1]["event"] == "done"


def test_adapt_v5_thinking_phase_and_done_fallback(monkeypatch) -> None:
    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        yield {
            "event": "output_text_delta",
            "data": {"delta": "think", "phase": "thinking"},
        }
        yield {"event": "reasoning_done", "data": {}}
        yield {"event": "output_text_delta", "data": {"delta": "answer"}}
        yield {
            "event": "request_completion",
            "data": {"status": "completed", "finish_reason": "stop"},
        }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    turn = native_agent.NativeTurn(
        conversation_id="c1", agent_run_id="r1", protocol="v5", user_message_id="m1"
    )
    body = {
        "history_id_list": [],
        "input": {"user_message": {"messages": [{"type": "text", "text_content": "hi"}]}},
        "run_context": {},
    }
    events = _collect(native_v5.adapt_v5(object(), "t", "u", None, turn, body, {}))
    assert events[0] == {"event": "reasoning_delta", "data": {"delta": "think"}}
    assert events[1] == {"event": "text_delta", "data": {"delta": "answer"}}


def test_v5_p2_request_builders() -> None:
    turn = native_agent.NativeTurn(
        conversation_id="c1", agent_run_id="r1", protocol="v5", user_message_id="m1"
    )
    body = native_v5.build_new_body(
        {"config_name": "m"},
        [],
        prompt="hi",
        turn=turn,
        capabilities_extra={
            "available_tool_list": ["Read"],
            "sub_session_agents": [{"name": "Explore"}],
            "sub_session_agent_groups": {"default": ["Explore"]},
        },
        body_extra={
            "render_state": native_v5.build_render_state(
                current_mode="planspec", plan_mode_activated=True
            ),
        },
    )
    caps = body["run_context"]["capabilities"]
    assert caps["available_tool_list"] == [
        "DeferExecuteTool",
        "ToolSearch",
        "Read",
    ]
    assert caps["sub_session_agent_groups"] == {"default": ["Explore"]}
    assert body["render_state"]["current_mode"] == "planspec"
    inbox = native_v5.build_inbox(
        [
            native_v5.build_inbox_sub_session_result("run1", "call1", output="ok"),
            native_v5.build_inbox_agent_message("msg1", "conv1"),
            native_v5.build_inbox_async_tool_result("tc1", "tool1"),
        ]
    )
    assert len(inbox["items"]) == 3
    assert "sub_session_result" in inbox["items"][0]


def test_translator_streams_tool_call_deltas() -> None:
    translator = OpenAIStreamTranslator(
        "test-model",
        tools_expected=True,
        tool_schemas={"get_weather": {"type": "object"}},
    )
    chunks = []
    chunks += translator.feed(
        {
            "event": "tool_call_start",
            "data": {"tool_call": {"id": "call_1", "name": "get_weather"}},
        }
    )
    for fragment in ['{"city":', '"Par', 'is"}']:
        chunks += translator.feed(
            {
                "event": "tool_call_delta",
                "data": {
                    "id": "call_1",
                    "name": "get_weather",
                    "arguments_delta": fragment,
                },
            }
        )
    chunks += translator.feed(
        {
            "event": "tool_call_done",
            "data": {
                "id": "call_1",
                "name": "get_weather",
                "arguments": '{"city":"Paris"}',
            },
        }
    )
    chunks += translator.feed(
        {"event": "done", "data": {"finish_reason": "tool_calls"}}
    )
    chunks += translator.finalize()
    streamed_args = ""
    header_seen = False
    for chunk in chunks:
        if not chunk.startswith("data: ") or "[DONE]" in chunk:
            continue
        payload = json.loads(chunk[6:])
        delta = payload["choices"][0]["delta"]
        for call in delta.get("tool_calls") or []:
            if call.get("function", {}).get("name"):
                header_seen = True
            streamed_args += call.get("function", {}).get("arguments") or ""
    assert header_seen
    assert streamed_args == '{"city":"Paris"}'
    result = translator.result()
    message = result["choices"][0]["message"]
    assert result["choices"][0]["finish_reason"] == "tool_calls"
    assert message["tool_calls"][0]["function"]["arguments"] == '{"city":"Paris"}'


def test_translator_keeps_final_arguments_when_streamed_dropped_content() -> None:
    """写入器丢了片段时增量与最终参数不同：参数增量从未下发，最终参数以 done 为准。"""

    translator = OpenAIStreamTranslator(
        "test-model",
        tools_expected=True,
        tool_schemas={"write_script": {"type": "object"}},
    )
    translator.feed(
        {
            "event": "tool_call_start",
            "data": {"tool_call": {"id": "call_1", "name": "write_script"}},
        }
    )
    # 写入器提前关闭 script 之后拼出的增量
    for fragment in ['{"description":"save","script":', '"","timeout":30}']:
        translator.feed(
            {
                "event": "tool_call_delta",
                "data": {
                    "id": "call_1",
                    "name": "write_script",
                    "arguments_delta": fragment,
                },
            }
        )
    translator.feed(
        {
            "event": "tool_call_done",
            "data": {
                "id": "call_1",
                "name": "write_script",
                "arguments": '{"description":"save","script":"print(1)","timeout":30}',
            },
        }
    )
    translator.feed({"event": "done", "data": {"finish_reason": "tool_calls"}})
    translator.finalize()
    message = translator.result()["choices"][0]["message"]
    assert (
        message["tool_calls"][0]["function"]["arguments"]
        == '{"description":"save","script":"print(1)","timeout":30}'
    )


def test_v5_resume_history_matching_and_body() -> None:
    from app.api.openai_routes import _v5_history_matches_payload

    history_raw = {
        "raw_messages": [
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "Hi there"}],
                "tool_calls": [
                    {
                        "id": "call_1",
                        "function_call": {"name": "get_weather"},
                    }
                ],
            }
        ]
    }
    session = SimpleNamespace(
        pending=[],
        histories=[
            {
                "history_id": "h1",
                "messages": json.dumps(history_raw),
            }
        ],
    )
    messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "Hi there",
            "tool_calls": [
                {"id": "call_1", "function": {"name": "get_weather"}}
            ],
        },
        {"role": "user", "content": "next"},
    ]
    assert _v5_history_matches_payload(session, messages)
    assert not _v5_history_matches_payload(session, messages[:1])
    assert not _v5_history_matches_payload(
        session,
        [
            messages[0],
            {
                "role": "assistant",
                "content": "Hi there!",
                "tool_calls": [{"id": "call_1", "function": {"name": "get_weather"}}],
            },
            messages[2],
        ],
    )
    assert not _v5_history_matches_payload(
        SimpleNamespace(pending=[{"id": "x"}], histories=session.histories),
        messages,
    )
    turn = native_agent.NativeTurn(
        conversation_id="c1",
        agent_run_id="r1",
        protocol="v5",
        context_id="ctx_1",
        user_message_id="m2",
        history_ids=["h1"],
        histories=[{"history_id": "h1", "messages": "{}"}],
    )
    body = native_v5.build_resume_body(
        turn,
        prompt="next",
        image_ids=["img_1"],
        effort="high",
        histories=turn.histories,
        user_message_extra={"scheduled_task": native_v5.build_scheduled_task_input("t1")},
        input_extra={"inbox": native_v5.build_inbox([])},
    )
    assert body["context_id"] == "ctx_1"
    assert body["history_id_list"] == ["h1"]
    assert body["histories"] == turn.histories
    assert body["input"]["user_message"]["messages"] == [
        {"type": "text", "text_content": "next"},
        {"type": "image", "image_id": "img_1"},
    ]
    assert body["input"]["user_message"]["scheduled_task"] == {
        "task_id": "t1",
        "task_name": "",
    }
    assert body["input"]["inbox"] == {"items": [], "materials": []}
    assert body["options"] == {"reasoning_effort_level": "high"}
    assert "after_compaction" not in body
    turn.after_compaction = True
    resumed = native_v5.build_resume_body(turn, prompt="next")
    assert resumed["after_compaction"] is True
    continued = native_v5.build_continue_body(turn, [])
    assert continued["after_compaction"] is True


def test_v5_resume_body_reapplies_tool_protocol_rule() -> None:
    turn = native_agent.NativeTurn(
        conversation_id="c1",
        agent_run_id="r1",
        protocol="v5",
        context_id="ctx_1",
        user_message_id="m2",
        history_ids=["h1"],
    )
    entries = [
        {"name": "get_weather", "description": "", "input_schema": "{}"}
    ]
    body = native_v5.build_resume_body(
        turn, prompt="继续", entries=entries
    )
    text = body["input"]["user_message"]["messages"][0]["text_content"]
    assert text.startswith("继续")
    assert "V5 Tool Calling Protocol" in text
    assert "DeferExecuteTool" in text
    # 没有工具时不追加协议约束
    plain = native_v5.build_resume_body(turn, prompt="继续")
    assert "V5 Tool Calling Protocol" not in plain["input"]["user_message"]["messages"][0]["text_content"]
    fresh = native_v5.build_new_body(
        {"config_name": "m"}, [], prompt="hi", turn=turn
    )
    assert "after_compaction" not in fresh
    flagged = native_v5.build_new_body(
        {"config_name": "m"},
        [],
        prompt="hi",
        turn=turn,
        after_compaction=True,
    )
    assert flagged["after_compaction"] is True
    fork = native_v5.build_fork_body(
        {"config_name": "m"},
        [],
        prompt="branch",
        turn=turn,
        history_id_list=["h1"],
        histories=turn.histories,
        claude_fork_source={"history_id": "h1", "tool_call_id": "call_1"},
    )
    assert fork["run_context"]["claude_fork_source"] == {
        "history_id": "h1",
        "tool_call_id": "call_1",
    }


def test_adapt_v5_history_events_seed_and_replace(monkeypatch) -> None:
    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        yield {
            "event": "history",
            "data": {"history": {"history_id": "h2", "source": "llm_default"}},
        }
        yield {
            "event": "history",
            "data": {
                "history": {"history_id": "h3", "source": "llm_default"},
                "replaces_history_ids": ["h1", "h2"],
            },
        }
        yield {
            "event": "request_completion",
            "data": {"status": "completed", "finish_reason": "stop"},
        }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    turn = native_agent.NativeTurn(
        conversation_id="c1",
        agent_run_id="r1",
        protocol="v5",
        user_message_id="m1",
        history_ids=["h0"],
        histories=[{"history_id": "h0"}],
    )
    body = {
        "history_id_list": ["h0"],
        "histories": [
            {"history_id": "h0"},
            {"history_id": "h1"},
        ],
        "input": {"user_message": {"messages": [{"type": "text", "text_content": "hi"}]}},
        "run_context": {},
    }
    events = _collect(native_v5.adapt_v5(object(), "t", "u", None, turn, body, {}))
    assert events[-1]["event"] == "done"
    assert turn.history_ids == ["h0", "h3"]
    assert [item["history_id"] for item in turn.histories] == ["h0", "h3"]


def test_adapt_v5_mixed_internal_and_client_calls_stores_auto_results(monkeypatch) -> None:
    calls = []

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        calls.append(json.loads(json.dumps(body)))
        if len(calls) == 1:
            for call_id, name, args, index in (
                (
                    "call_view",
                    "mcp_local_view_image",
                    '{"params":{"index":0}}',
                    0,
                ),
                (
                    "call_weather",
                    "mcp_local_get_weather",
                    '{"params":{"city":"Paris"}}',
                    1,
                ),
            ):
                yield {
                    "event": "tool_call_delta",
                    "data": {
                        "index": index,
                        "tool_call_id": call_id,
                        "tool_name": "DeferExecuteTool",
                        "arguments_delta": json.dumps({"toolName": name}),
                        "execution_target": "harness",
                    },
                }
                yield {
                    "event": "tool_call_delta",
                    "data": {
                        "index": index,
                        "tool_call_id": call_id,
                        "tool_name": "DeferExecuteTool",
                        "arguments_delta": args,
                        "execution_target": "harness",
                    },
                }
            yield {
                "event": "request_completion",
                "data": {"status": "completed", "finish_reason": "tool_calls"},
            }
        else:
            yield {"event": "output_text_delta", "data": {"delta": "done"}}
            yield {
                "event": "request_completion",
                "data": {"status": "completed", "finish_reason": "stop"},
            }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    turn = native_agent.NativeTurn(
        conversation_id="c1", agent_run_id="r1", protocol="v5", user_message_id="m1"
    )
    body = {
        "history_id_list": [],
        "input": {"user_message": {"messages": [{"type": "text", "text_content": "hi"}]}},
        "run_context": {},
    }
    back_map = {
        "mcp_local_view_image": "view_image",
        "mcp_local_get_weather": "get_weather",
    }

    def auto_tool(item, args):
        return native_v5.tool_result_entry(item["id"], item["v5_name"], "img ok")

    events = _collect(
        native_v5.adapt_v5(
            object(),
            "t",
            "u",
            None,
            turn,
            body,
            back_map,
            auto_tool=auto_tool,
            internal_tools={"view_image"},
        )
    )
    assert len(calls) == 1
    assert [item["name"] for item in turn.pending] == ["get_weather"]
    assert turn.auto_results[0]["tool_call_id"] == "call_view"
    assert not [e for e in events if e["event"] == "tool_call_start" and e["data"]["tool_call"]["name"] == "view_image"]
    assert any(
        e["event"] == "tool_call_start"
        and e["data"]["tool_call"]["name"] == "get_weather"
        for e in events
    )
    assert events[-1]["event"] == "turn_completion"


def test_adapt_v5_final_arguments_use_merged_params_when_writer_drops(
    monkeypatch,
) -> None:
    """上游把新参数和另一个参数的开头放进同一片段：拼接会丢内容，最终参数以合并结果为准。"""

    # 实测顺序：timeout 与 script 的开头同片到达，之后 script 还在继续写
    fragments = [
        '{"toolName":"mcp_local_write_"}',
        '{"params":{"description":"save"},"toolName":"script"}',
        '{"params":{"description":" the file","script":"import "}}',
        '{"params":{"script":" json\\n","timeout":30}}',
        '{"params":{"script":"print(1)\\n"}}',
        '{"params":{"script":"print(2)\\n"}}',
    ]

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        for fragment in fragments:
            yield {
                "event": "tool_call_delta",
                "data": {
                    "index": 0,
                    "tool_call_id": "call_1",
                    "tool_name": "DeferExecuteTool",
                    "execution_target": "harness",
                    "arguments_delta": fragment,
                },
            }
        yield {"event": "tool_call_done", "data": {"tool_call_id": "call_1"}}
        yield {
            "event": "request_completion",
            "data": {"status": "completed", "finish_reason": "tool_calls"},
        }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    turn = native_agent.NativeTurn(
        conversation_id="c1", agent_run_id="r1", protocol="v5", user_message_id="m1"
    )
    body = {
        "history_id_list": [],
        "input": {"user_message": {"messages": [{"type": "text", "text_content": "hi"}]}},
        "run_context": {},
    }
    events = _collect(
        native_v5.adapt_v5(
            object(), "t", "u", None, turn, body, {"mcp_local_write_script": "write_script"}
        )
    )
    expected = {
        "description": "save the file",
        "script": "import  json\nprint(1)\nprint(2)\n",
        "timeout": 30,
    }
    done = next(e for e in events if e["event"] == "tool_call_done")
    assert json.loads(done["data"]["arguments"]) == expected
    assert json.loads(turn.pending[0]["arguments"]) == expected
    assert events[-1]["event"] == "turn_completion"


def test_adapt_v5_cloud_and_client_calls_store_cloud_result(monkeypatch) -> None:
    calls = []
    invoked = []

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        calls.append(json.loads(json.dumps(body)))
        if len(calls) == 1:
            yield {
                "event": "tool_call_delta",
                "data": {
                    "index": 0,
                    "tool_call_id": "call_search",
                    "tool_name": "ToolSearch",
                    "arguments_delta": '{"queries":["weather"]}',
                    "execution_target": "cloud",
                },
            }
            yield {
                "event": "tool_call_delta",
                "data": {
                    "index": 1,
                    "tool_call_id": "call_weather",
                    "tool_name": "DeferExecuteTool",
                    "arguments_delta": '{"toolName":"mcp_local_get_weather","params":{"city":"Paris"}}',
                    "execution_target": "harness",
                },
            }
            yield {
                "event": "request_completion",
                "data": {"status": "completed", "finish_reason": "tool_calls"},
            }
        else:
            yield {"event": "output_text_delta", "data": {"delta": "done"}}
            yield {
                "event": "request_completion",
                "data": {"status": "completed", "finish_reason": "stop"},
            }

    async def fake_invoke(config, token, user_id, device, body, **kwargs):
        invoked.append(dict(body))
        return {
            "code": 0,
            "message": "success",
            "tool_result": {
                "tool_call_id": body["tool_call_id"],
                "tool_name": body["tool_name"],
                "status": "success",
                "content": "Found 1 tool",
            },
            "dynamic_tool_names": ["mcp_local_get_weather"],
            "recovery_action": "",
            "httpcode": 200,
            "httpresponse": "",
        }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    monkeypatch.setattr(native_v5, "invoke_v5", fake_invoke)
    turn = native_agent.NativeTurn(
        conversation_id="c1", agent_run_id="r1", protocol="v5", user_message_id="m1"
    )
    body = {
        "history_id_list": [],
        "input": {"user_message": {"messages": [{"type": "text", "text_content": "hi"}]}},
        "run_context": {},
    }
    back_map = {"mcp_local_get_weather": "get_weather"}
    events = _collect(
        native_v5.adapt_v5(object(), "t", "u", None, turn, body, back_map)
    )
    assert len(calls) == 1
    assert invoked and invoked[0]["tool_name"] == "ToolSearch"
    assert [item["name"] for item in turn.pending] == ["get_weather"]
    assert turn.auto_results[0]["tool_call_id"] == "call_search"
    assert events[-1]["event"] == "turn_completion"


def test_invoke_v5_full_response_and_rebuild_context(monkeypatch) -> None:
    import httpx

    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if len(captured) == 1:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "message": "success",
                    "tool_result": {"status": "success", "content": "ok"},
                    "dynamic_tool_names": ["mcp_local_get_weather"],
                    "recovery_action": "",
                    "httpcode": 200,
                    "httpresponse": "200",
                },
            )
        return httpx.Response(
            200,
            json={
                "code": 5300001,
                "message": "context is unavailable",
                "recovery_action": "rebuild_context",
            },
        )

    monkeypatch.setattr(native_agent, "_urls", lambda config, path: ["http://test" + path])
    monkeypatch.setattr(native_agent, "_request_clock", lambda: (100, 1000))
    monkeypatch.setattr(native_agent, "encrypt_body", lambda plain, *, pin, at: "enc")
    monkeypatch.setattr(native_agent, "_headers", lambda *args, **kwargs: {})
    transport = httpx.MockTransport(handler)
    config = SimpleNamespace(model_gateway="http://test")
    response = asyncio.run(
        native_v5.invoke_v5(
            config,
            "token",
            "user",
            None,
            {"context_id": "ctx", "tool_call_id": "c1", "tool_name": "ToolSearch", "arguments": "{}"},
            transport=transport,
        )
    )
    assert response["dynamic_tool_names"] == ["mcp_local_get_weather"]
    assert response["tool_result"]["content"] == "ok"
    assert captured[0].headers["x-trae-request-id"].startswith("req_")
    with pytest.raises(native_agent.NativeUnavailable, match="rebuild_context"):
        asyncio.run(
            native_v5.invoke_v5(
                config,
                "token",
                "user",
                None,
                {"context_id": "ctx", "tool_call_id": "c2", "tool_name": "ToolSearch", "arguments": "{}"},
                transport=transport,
            )
        )
    assert len(captured) == 2


def test_stop_v5_posts_action_and_handles_invalid_context(monkeypatch) -> None:
    import httpx

    captured = []

    def capture_encrypt(plain, *, pin, at):
        captured.append(json.loads(plain))
        return "enc"

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.content)
        return httpx.Response(200, json={"code": 0, "message": "success"})

    monkeypatch.setattr(native_agent, "_urls", lambda config, path: ["http://test" + path])
    monkeypatch.setattr(native_agent, "_request_clock", lambda: (100, 1000))
    monkeypatch.setattr(native_agent, "encrypt_body", capture_encrypt)
    monkeypatch.setattr(native_agent, "_headers", lambda *args, **kwargs: {})
    config = SimpleNamespace(model_gateway="http://test")
    ok = asyncio.run(
        native_v5.stop_v5(
            config,
            "token",
            "user",
            None,
            "ctx_1",
            "cancel",
            transport=httpx.MockTransport(handler),
        )
    )
    assert ok is True
    assert captured[0] == {"context_id": "ctx_1", "action": "cancel"}
    assert captured[1] == b"enc"
    assert asyncio.run(
        native_v5.stop_v5(
            config,
            "token",
            "user",
            None,
            "",
            "cancel",
            transport=httpx.MockTransport(handler),
        )
    ) is False


def test_adapt_v5_interrupted_status_maps_to_error(monkeypatch) -> None:
    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        yield {
            "event": "request_completion",
            "data": {"status": "interrupted"},
        }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    turn = native_agent.NativeTurn(
        conversation_id="c1", agent_run_id="r1", protocol="v5", user_message_id="m1"
    )
    body = {
        "history_id_list": [],
        "input": {"user_message": {"messages": [{"type": "text", "text_content": "hi"}]}},
        "run_context": {},
    }
    with pytest.raises(Exception, match="interrupted"):
        _collect(native_v5.adapt_v5(object(), "t", "u", None, turn, body, {}))


def test_compact_v5_collects_updates(monkeypatch) -> None:
    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        assert path == native_v5.COMPACT_PATH
        yield {
            "event": "compaction",
            "data": {
                "updates": [
                    {"history_id": "h1", "summary": "{}", "token_usage": 10}
                ]
            },
        }
        yield {"event": "compact_finish", "data": {"compact_id": "c1"}}
        yield {
            "event": "request_completion",
            "data": {"status": "completed", "finish_reason": "stop"},
        }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    updates = asyncio.run(
        native_v5.compact_v5(
            object(),
            "t",
            "u",
            None,
            {"context_id": "ctx", "history_id_list": ["h1"]},
        )
    )
    assert updates == [{"history_id": "h1", "summary": "{}", "token_usage": 10}]
