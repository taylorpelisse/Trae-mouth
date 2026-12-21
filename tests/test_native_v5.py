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


def _sent_body(body):
    """V5 路径传给 stream_native 的请求体是序列化后的字节，这里还原成字典。"""
    return json.loads(body) if isinstance(body, bytes) else body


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
    assert "[Tool use in this session]" in once
    # 规则给出正面步骤和示例；只强调「不要用裸名字」的旧写法会让模型照着
    # 提示词末尾出现的工具名直接调用。
    assert "ToolSearch" in once and "DeferExecuteTool" in once
    assert "Never directly emit a client tool call" not in once
    assert native_v5.prompt_with_tool_rules(once, entry) == once


def test_retry_rule_lists_rejected_tools() -> None:
    assert native_v5.retry_rule([]) == ""
    assert native_v5.retry_rule(None) == ""
    rule = native_v5.retry_rule(["Bash", "Read", "Bash"])
    assert native_v5.REJECTED_CALL_MARK in rule
    assert "Bash, Read" in rule
    assert "ToolSearch" in rule and "DeferExecuteTool" in rule


def test_adapt_v5_records_rejected_direct_tool_calls(monkeypatch) -> None:
    """模型直接按工具名调用：服务端不下发调用，只在历史里留下拒绝结果。"""
    rejected = (
        '{"raw_messages":[{"role":"tool","content":[{"type":"text","text":"error: '
        "\\n\\nTool's name %s is not available in given tool list. Can model try "
        'again with the right toolcall?"}]}],"mode":"Raw"}'
    )

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        yield {"event": "reasoning_delta", "data": {"delta": "let me read the file"}}
        yield {
            "event": "history",
            "data": {"history": {"history_id": "h1", "source": "llm_default", "messages": "{}"}},
        }
        for index, name in enumerate(("Read", "Bash", "Read")):
            yield {
                "event": "history",
                "data": {"history": {
                    "history_id": "h%d" % (index + 2), "source": name,
                    "messages": rejected % name,
                }},
            }
        yield {"event": "token_usage", "data": {"prompt_tokens": 20, "completion_tokens": 5}}
        yield {
            "event": "request_completion",
            "data": {"status": "completed", "finish_reason": "tool_calls"},
        }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    turn = native_agent.NativeTurn(conversation_id="c1", protocol="v5", user_message_id="m1")
    events = _collect(native_v5.adapt_v5(object(), "t", "u", None, turn, {}, {}))

    assert turn.rejected_tool_names == ["Read", "Bash"]
    assert not any(item["event"].startswith("tool_call") for item in events)
    assert events[-1] == {"event": "done", "data": {"finish_reason": "tool_calls"}}


def test_v5_route_rebuild_reminds_after_rejected_direct_calls(
    config, monkeypatch
) -> None:
    """直接调用被拒绝后，同一请求内重建的那一轮要带上针对性提醒。"""
    import httpx
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.upstream import native_billing
    from tests.test_openai_api import auth, prepare

    class FakeTracker:
        def __init__(self, *args, **kwargs):
            pass

        async def before(self, *args, **kwargs):
            return None

        async def after(self, *args, **kwargs):
            return None

        async def drop(self, *args, **kwargs):
            return None

        async def close(self):
            return None

    monkeypatch.setattr(native_billing, "NativeBillingTracker", FakeTracker)
    config.api_key = "test-key"
    config.native_tools = True
    config.native_v5 = True
    app = create_app(
        config,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(500, text="unexpected request")
        ),
    )
    prompts: list[str] = []

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        prompts.append(_sent_body(body)["input"]["user_message"]["messages"][0]["text_content"])
        yield {"event": "context_config", "data": {"context_id": "ctx-1"}}
        if len(prompts) == 1:
            yield {"event": "reasoning_delta", "data": {"delta": "let me read it"}}
            yield {
                "event": "history",
                "data": {"history": {
                    "history_id": "h1", "source": "Read",
                    "messages": "Tool's name Read is not available in given tool list",
                }},
            }
            yield {
                "event": "request_completion",
                "data": {"status": "completed", "finish_reason": "tool_calls"},
            }
            return
        yield {
            "event": "tool_call_delta",
            "data": {
                "index": 0,
                "tool_call_id": "call_weather",
                "tool_name": "DeferExecuteTool",
                "arguments_delta": '{"toolName":"mcp_local_get_weather","params":{"city":"Paris"}}',
                "execution_target": "harness",
            },
        }
        yield {"event": "tool_call_done", "data": {"tool_call_id": "call_weather"}}
        yield {
            "event": "request_completion",
            "data": {"status": "completed", "finish_reason": "tool_calls"},
        }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    with TestClient(app) as client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "weather in Paris?"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "get_weather",
                            "parameters": {
                                "type": "object",
                                "properties": {"city": {"type": "string"}},
                            },
                        },
                    }
                ],
            },
        )

    assert response.status_code == 200, response.text
    assert len(prompts) == 2
    assert "[Tool use in this session]" in prompts[0]
    assert native_v5.REJECTED_CALL_MARK not in prompts[0]
    assert native_v5.REJECTED_CALL_MARK in prompts[1]
    assert "rejected, so nothing was executed: Read." in prompts[1]
    call = response.json()["choices"][0]["message"]["tool_calls"][0]
    assert call["function"]["name"] == "get_weather"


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
    """关闭跳过压缩时保持原流程：上游要求压缩，网关压缩后带标记重试。"""
    calls = []

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        calls.append((path, json.loads(json.dumps(_sent_body(body)))))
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
    config = SimpleNamespace(native_v5_skip_compaction=False)
    events = _collect(native_v5.adapt_v5(config, "t", "u", None, turn, body, {}))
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


def _compaction_then_ok(monkeypatch, calls: list) -> None:
    """第一轮 generate 被要求压缩，之后各轮正常完成；记录每次收到的请求体。"""

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        calls.append((path, _sent_body(body)))
        if len(calls) == 1:
            yield {"event": "context_config", "data": {"context_id": "ctx_1"}}
            yield {
                "event": "request_completion",
                "data": {
                    "status": "compaction_required",
                    "compact_history_ids": ["h1", "h2"],
                    "compact_prompt_intent": {},
                },
            }
            return
        yield {"event": "context_config", "data": {"context_id": "ctx_1"}}
        yield {"event": "output_text_delta", "data": {"delta": "ok"}}
        yield {
            "event": "request_completion",
            "data": {"status": "completed", "finish_reason": "stop"},
        }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)


def test_adapt_v5_compaction_is_skipped_by_default(monkeypatch) -> None:
    """默认不执行压缩：用户消息那一轮被要求压缩时，同一份输入带标记重发，历史不变。"""
    calls: list = []
    _compaction_then_ok(monkeypatch, calls)
    turn = native_agent.NativeTurn(
        conversation_id="c1",
        agent_run_id="r1",
        protocol="v5",
        user_message_id="m1",
        history_ids=["h1", "h2"],
    )
    body = {
        "history_id_list": ["h1", "h2"],
        "input": {"user_message": {"messages": [{"type": "text", "text_content": "hi"}]}},
        "run_context": {},
    }
    events = _collect(native_v5.adapt_v5(SimpleNamespace(), "t", "u", None, turn, body, {}))
    assert [path for path, _ in calls] == [
        native_v5.GENERATE_PATH,
        native_v5.GENERATE_PATH,
    ]
    retry = calls[1][1]
    assert retry["after_compaction"] is True
    assert retry["input"] == body["input"]
    assert retry["history_id_list"] == ["h1", "h2"]
    # 开关带来的标记不记到会话上，关掉开关后这段会话恢复原行为
    assert turn.after_compaction is False
    assert events[-1]["event"] == "done"


def test_adapt_v5_compaction_on_tool_results_is_skipped(monkeypatch) -> None:
    """回灌工具结果时被要求压缩：结果已被上游收下不能重发，改为带标记请求继续生成。"""
    calls: list = []
    _compaction_then_ok(monkeypatch, calls)
    turn = native_agent.NativeTurn(
        conversation_id="c1",
        agent_run_id="r1",
        protocol="v5",
        user_message_id="m1",
        context_id="ctx_1",
        history_ids=["h1", "h2"],
    )
    body = native_v5.build_continue_body(
        turn,
        [
            {
                "tool_call_id": "call_1",
                "tool_name": native_v5.DEFER_TOOL,
                "status": "success",
                "content": "done",
                "is_truncated": False,
            }
        ],
    )
    events = _collect(native_v5.adapt_v5(SimpleNamespace(), "t", "u", None, turn, body, {}))
    assert [path for path, _ in calls] == [
        native_v5.GENERATE_PATH,
        native_v5.GENERATE_PATH,
    ]
    retry = calls[1][1]
    assert retry["after_compaction"] is True
    assert "tool_results" not in retry["input"]
    assert retry["turn"]["user_message_id"] == "m1"
    assert retry["history_id_list"] == ["h1", "h2"]
    assert turn.after_compaction is False
    assert events[-1]["event"] == "done"


def test_adapt_v5_gives_up_when_compaction_is_still_required(monkeypatch) -> None:
    """带标记重试后上游仍要求压缩：放弃 V5 交给调用方回退，始终不执行压缩。"""
    calls: list = []

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        calls.append(path)
        yield {"event": "context_config", "data": {"context_id": "ctx_1"}}
        yield {
            "event": "request_completion",
            "data": {
                "status": "compaction_required",
                "compact_history_ids": ["h1"],
                "compact_prompt_intent": {},
            },
        }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    turn = native_agent.NativeTurn(
        conversation_id="c1", agent_run_id="r1", protocol="v5", user_message_id="m1"
    )
    body = {
        "history_id_list": ["h1"],
        "input": {"user_message": {"messages": [{"type": "text", "text_content": "hi"}]}},
        "run_context": {},
    }
    with pytest.raises(
        native_agent.NativeUnavailable, match="compaction still required"
    ):
        _collect(native_v5.adapt_v5(SimpleNamespace(), "t", "u", None, turn, body, {}))
    assert calls == [native_v5.GENERATE_PATH, native_v5.GENERATE_PATH]


def test_v5_requests_carry_the_flag_by_default(monkeypatch) -> None:
    """开关默认开启：新建、复用、回灌工具结果三类 V5 请求都带标记；关闭后恢复原样。"""
    config = SimpleNamespace(native_v5_skip_compaction=True)
    turn = native_agent.NativeTurn(
        conversation_id="c1", agent_run_id="r1", protocol="v5", user_message_id="m1"
    )
    resume = native_v5.build_resume_body(
        turn,
        prompt="hi",
        after_compaction=native_v5.skip_compaction(config),
    )
    continue_body = native_v5.build_continue_body(
        turn, [], after_compaction=native_v5.skip_compaction(config)
    )
    assert resume["after_compaction"] is True
    assert continue_body["after_compaction"] is True

    off = SimpleNamespace(native_v5_skip_compaction=False)
    assert "after_compaction" not in native_v5.build_resume_body(turn, prompt="hi")
    assert "after_compaction" not in native_v5.build_continue_body(turn, [])
    # 会话自己带标记时，无论开关如何都带上
    flagged = native_agent.NativeTurn(
        conversation_id="c1", agent_run_id="r1", protocol="v5", after_compaction=True
    )
    assert native_v5.build_resume_body(flagged, prompt="hi")["after_compaction"] is True


def test_adapt_v5_history_required_uses_inline_histories(monkeypatch) -> None:
    calls = []
    history = {"history_id": "h1", "messages": "{}"}

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        calls.append(json.loads(json.dumps(_sent_body(body))))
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
        calls.append(json.loads(json.dumps(_sent_body(body))))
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
        calls.append(json.loads(json.dumps(_sent_body(body))))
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


def test_adapt_v5_output_length_uses_trae_request_id(monkeypatch) -> None:
    calls = []

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        calls.append(json.loads(json.dumps(_sent_body(body))))
        native_agent.CURRENT_TRAE_REQUEST_ID.set(f"req_src_{len(calls)}")
        if len(calls) <= 2:
            yield {"event": "context_config", "data": {"context_id": "ctx_1"}}
            yield {
                "event": "error",
                "data": {
                    "code": 987,
                    "message": "exceeded output window",
                    "output_length": {
                        "partial_history_id": f"part_{len(calls)}"
                    },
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
    )
    body = {
        "history_id_list": [],
        "input": {"user_message": {"messages": [{"type": "text", "text_content": "hi"}]}},
        "run_context": {},
    }
    token = native_agent.CURRENT_TRAE_REQUEST_ID.set("")
    try:
        events = _collect(native_v5.adapt_v5(object(), "t", "u", None, turn, body, {}))
    finally:
        native_agent.CURRENT_TRAE_REQUEST_ID.reset(token)
    assert len(calls) == 3
    assert calls[1]["input"]["output_length_continuation"] == {
        "source_request_id": "req_src_1",
        "partial_history_id": "part_1",
    }
    assert calls[2]["input"]["output_length_continuation"] == {
        "source_request_id": "req_src_2",
        "partial_history_id": "part_2",
    }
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
    assert "[Tool use in this session]" in text
    assert "DeferExecuteTool" in text
    # 没有工具时不追加协议约束
    plain = native_v5.build_resume_body(turn, prompt="继续")
    assert "[Tool use in this session]" not in plain["input"]["user_message"]["messages"][0]["text_content"]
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
        calls.append(json.loads(json.dumps(_sent_body(body))))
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
        calls.append(json.loads(json.dumps(_sent_body(body))))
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


def test_adapt_v5_usage_reports_context_size_and_keeps_billed_sum(
    monkeypatch,
) -> None:
    """ToolSearch 让同一请求跑两个 generate：上下文不能按两份报给客户端。"""
    calls = []

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        calls.append(1)
        yield {
            "event": "token_usage",
            "data": {
                "prompt_tokens": 100 if len(calls) == 1 else 104,
                "completion_tokens": 10 if len(calls) == 1 else 6,
                "total_tokens": 110,
                "cache_read_input_tokens": 60,
            },
        }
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
        else:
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

    async def fake_invoke(config, token, user_id, device, body, **kwargs):
        return {
            "code": 0,
            "tool_result": {
                "tool_call_id": body["tool_call_id"],
                "tool_name": body["tool_name"],
                "status": "success",
                "content": "Found 1 tool",
            },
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
    events = _collect(
        native_v5.adapt_v5(
            object(), "t", "u", None, turn, body, {"mcp_local_get_weather": "get_weather"}
        )
    )

    assert len(calls) == 2
    usage = next(item for item in events if item["event"] == "token_usage")
    assert usage["data"]["usage"] == {
        "prompt_tokens": 104,
        "cache_read_input_tokens": 60,
        "completion_tokens": 16,
        "total_tokens": 120,
    }
    # 记账仍按上游实际计费的两轮输入
    assert turn.billed_prompt_tokens == 204


def test_adapt_v5_single_round_usage_is_unchanged(monkeypatch) -> None:
    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        yield {"event": "output_text_delta", "data": {"delta": "ok"}}
        yield {
            "event": "token_usage",
            "data": {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105},
        }
        yield {
            "event": "request_completion",
            "data": {"status": "completed", "finish_reason": "stop"},
        }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    turn = native_agent.NativeTurn(conversation_id="c1", protocol="v5", user_message_id="m1")
    events = _collect(native_v5.adapt_v5(object(), "t", "u", None, turn, {}, {}))

    assert [item["event"] for item in events] == [
        "text_delta",
        "token_usage",
        "done",
    ]
    assert events[1]["data"]["usage"] == {
        "prompt_tokens": 100,
        "completion_tokens": 5,
        "total_tokens": 105,
    }
    assert turn.billed_prompt_tokens == 100


def test_v5_route_reports_context_usage_and_bills_each_round(
    config, monkeypatch
) -> None:
    """客户端拿到单轮上下文大小，账单分摊拿到各轮输入之和。"""
    import httpx
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.upstream import native_billing
    from tests.test_openai_api import auth, prepare

    billed: list[int] = []

    class FakeTracker:
        def __init__(self, *args, **kwargs):
            pass

        async def before(self, *args, **kwargs):
            return None

        async def after(
            self, usage_id, request_id, prompt_tokens, reported_prompt=0, **kwargs
        ):
            billed.append((int(prompt_tokens), int(reported_prompt)))

        async def drop(self, *args, **kwargs):
            return None

        async def close(self):
            return None

    # 路由在建应用时创建记账器，替换类而不是实例
    monkeypatch.setattr(native_billing, "NativeBillingTracker", FakeTracker)
    config.api_key = "test-key"
    config.native_tools = True
    config.native_v5 = True
    app = create_app(
        config,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(500, text="unexpected request")
        ),
    )
    rounds = []

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        rounds.append(1)
        yield {"event": "context_config", "data": {"context_id": "ctx-1"}}
        yield {
            "event": "token_usage",
            "data": {
                "prompt_tokens": 100 if len(rounds) == 1 else 104,
                "completion_tokens": 10 if len(rounds) == 1 else 6,
                "total_tokens": 110,
            },
        }
        if len(rounds) == 1:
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
        else:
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
            "event": "tool_call_done",
            "data": {
                "tool_call_id": "call_search" if len(rounds) == 1 else "call_weather"
            },
        }
        yield {
            "event": "request_completion",
            "data": {"status": "completed", "finish_reason": "tool_calls"},
        }

    async def fake_invoke(config, token, user_id, device, body, **kwargs):
        return {
            "code": 0,
            "tool_result": {
                "tool_call_id": body["tool_call_id"],
                "tool_name": body["tool_name"],
                "status": "success",
                "content": "Found 1 tool",
            },
            "dynamic_tool_names": ["mcp_local_get_weather"],
        }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    monkeypatch.setattr(native_v5, "invoke_v5", fake_invoke)
    with TestClient(app) as client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "weather in Paris?"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "get_weather",
                            "parameters": {
                                "type": "object",
                                "properties": {"city": {"type": "string"}},
                            },
                        },
                    }
                ],
            },
        )

    assert response.status_code == 200, response.text
    assert response.headers.get("X-Trae-Channel") == "v5"
    assert len(rounds) == 2
    usage = response.json()["usage"]
    assert usage["prompt_tokens"] == 104
    assert usage["completion_tokens"] == 16
    assert usage["total_tokens"] == 120
    # 积分分摊用两轮输入之和 204；缓存折算基数是写入用量记录的单轮 104
    assert billed == [(204, 104)]


def test_credits_exhausted_recognizes_business_codes() -> None:
    """4008 和 1008 都按积分不足处理；其他业务码和恰好含这串数字的文本不算。"""
    from app.api.openai_routes import _credits_exhausted
    from app.upstream.ide_chat import UpstreamError

    assert _credits_exhausted(UpstreamError("x", 502, code="4008"))
    assert _credits_exhausted(UpstreamError("x", 502, code="1008"))
    assert _credits_exhausted(UpstreamError("upstream error (code 1008)", 502))
    assert _credits_exhausted(UpstreamError("code=1008; rejected", 502))
    assert _credits_exhausted(UpstreamError("Your requests have exceeded the quota.", 502))
    assert not _credits_exhausted(UpstreamError("rate limited", 502, code="4011"))
    assert not _credits_exhausted(UpstreamError("prompt_chars=1008230", 502))
    assert not _credits_exhausted(UpstreamError("code 10080", 502))


def test_interrupted_request_charges_estimated_credits(config, monkeypatch) -> None:
    """被中断的请求按本地估算扣积分；还没生成就失败的请求不扣。"""
    import time

    import httpx
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.upstream import native_billing
    from tests.test_openai_api import auth, prepare

    class FakeTracker:
        def __init__(self, *args, **kwargs):
            pass

        async def before(self, *args, **kwargs):
            return None

        async def after(self, *args, **kwargs):
            return None

        async def drop(self, *args, **kwargs):
            return None

        async def close(self):
            return None

    monkeypatch.setattr(native_billing, "NativeBillingTracker", FakeTracker)
    config.api_key = "test-key"
    config.native_tools = True
    config.native_v5 = True
    app = create_app(
        config,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(500, text="unexpected request")
        ),
    )
    mode = {"value": "interrupted"}

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        yield {"event": "context_config", "data": {"context_id": "ctx-1"}}
        if mode["value"] == "interrupted":
            yield {"event": "reasoning_delta", "data": {"delta": "thinking about the weather"}}
            yield {
                "event": "token_usage",
                "data": {"prompt_tokens": 1000, "completion_tokens": 20},
            }
            yield {
                "event": "error",
                # 请求侧错误：不算账号故障，账号不会被冷却，下一次请求还能选到它
                "data": {"code": 4001, "message": "param is invalid"},
            }
        else:
            yield {"event": "error", "data": {"code": 4011, "message": "rate limited"}}

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    store = app.state.accounts
    with TestClient(app) as client:
        account_id = prepare(app, client)
        now = int(time.time())
        # 账号余额 500；一条真实账单作为单价依据：1000 个输入 token 记 1 积分
        with store.db.tx() as conn:
            conn.execute(
                "INSERT INTO credit_balance(account_id, balance, spent, updated_at) VALUES(?,?,0,?)",
                (account_id, 500.0, now),
            )
            conn.execute(
                "INSERT INTO usage_events(request_id, account_id, model, status, prompt_tokens, "
                "completion_tokens, credits, billing_ok, billing_type, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("seed-price", account_id, "ide-test-model", 200, 1000, 10, 1.0, 1, "bill", now),
            )
        body = {
            "model": "ide-test-model",
            "messages": [{"role": "user", "content": "weather in Paris?"}],
            "stream": True,
            "tools": [
                {
                    "type": "function",
                    "function": {"name": "get_weather", "parameters": {"type": "object"}},
                }
            ],
        }

        interrupted = client.post("/v1/chat/completions", headers=auth(config), json=body)
        assert interrupted.status_code == 200, interrupted.text
        assert '"upstream_error"' in interrupted.text

        mode["value"] = "no-output"
        early = client.post("/v1/chat/completions", headers=auth(config), json=body)
        assert early.status_code == 502, early.text

        with store.db.read() as conn:
            rows = conn.execute(
                "SELECT status, credits, billing_type FROM usage_events "
                "WHERE request_id LIKE 'req_%' ORDER BY id"
            ).fetchall()
        balance = store.account_credit_balance(account_id)

    assert [(row["status"], float(row["credits"]), row["billing_type"]) for row in rows] == [
        (502, 1.0, "estimated"),
        (502, 0.0, "unknown"),
    ]
    assert balance == 499.0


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


def _streamed_args(chunks) -> str:
    parts: list[str] = []
    for chunk in chunks:
        if not chunk.startswith("data: ") or "[DONE]" in chunk:
            continue
        payload = json.loads(chunk[6:])
        delta = payload["choices"][0]["delta"]
        for call in delta.get("tool_calls") or []:
            parts.append(call.get("function", {}).get("arguments") or "")
    return "".join(parts)


def test_translator_streams_string_params_and_normalizes_rest() -> None:
    schema = {
        "type": "object",
        "properties": {
            "file_path": {"type": "string"},
            "content": {"type": "string"},
            "limit": {"type": "integer"},
            "flag": {"type": "boolean"},
        },
        "required": ["file_path", "content"],
    }
    translator = OpenAIStreamTranslator(
        "test-model", tools_expected=True, tool_schemas={"Write": schema}
    )
    chunks = translator.feed(
        {"event": "tool_call_start", "data": {"tool_call": {"id": "c1", "name": "Write"}}}
    )
    chunks += translator.feed(
        {
            "event": "tool_call_params",
            "data": {"id": "c1", "name": "Write", "params": {"file_path": "utils.py"}},
        }
    )
    chunks += translator.feed(
        {
            "event": "tool_call_params",
            "data": {
                "id": "c1",
                "name": "Write",
                "params": {"file_path": "utils.py", "content": "def add(a, b):\n"},
            },
        }
    )
    chunks += translator.feed(
        {
            "event": "tool_call_params",
            "data": {
                "id": "c1",
                "name": "Write",
                "params": {
                    "file_path": "utils.py",
                    "content": "def add(a, b):\n    return a + b\n",
                    "limit": "",
                },
            },
        }
    )
    partial = _streamed_args(chunks)
    assert partial.startswith('{"file_path":"utils.py","content":"def add(a, b):\\n')
    assert "return a + b" in partial
    # 还没收齐：流式字段保持未闭合，客户端能看到内容在增长
    assert not partial.endswith("}")

    final = {
        "file_path": "utils.py",
        "content": "def add(a, b):\n    return a + b\n",
        "limit": "",
        "flag": "true",
    }
    chunks += translator.feed(
        {
            "event": "tool_call_done",
            "data": {"id": "c1", "name": "Write", "arguments": json.dumps(final)},
        }
    )
    chunks += translator.feed({"event": "done", "data": {"finish_reason": "tool_calls"}})
    chunks += translator.finalize()
    streamed = _streamed_args(chunks)
    assert json.loads(streamed) == {
        "file_path": "utils.py",
        "content": "def add(a, b):\n    return a + b\n",
        "flag": True,
    }
    message = translator.result()["choices"][0]["message"]
    assert message["tool_calls"][0]["function"]["arguments"] == streamed


def test_translator_streams_late_string_growth() -> None:
    """数值字段到达后字符串继续追加（写入器会提前关闭字符串），流式仍能接上。"""

    schema = {
        "type": "object",
        "properties": {
            "description": {"type": "string"},
            "script": {"type": "string"},
            "timeout": {"type": "integer"},
        },
    }
    translator = OpenAIStreamTranslator(
        "test-model", tools_expected=True, tool_schemas={"write_script": schema}
    )
    chunks = translator.feed(
        {
            "event": "tool_call_start",
            "data": {"tool_call": {"id": "c1", "name": "write_script"}},
        }
    )
    chunks += translator.feed(
        {
            "event": "tool_call_params",
            "data": {
                "id": "c1",
                "name": "write_script",
                "params": {"description": "save", "script": "print(1)"},
            },
        }
    )
    chunks += translator.feed(
        {
            "event": "tool_call_params",
            "data": {
                "id": "c1",
                "name": "write_script",
                "params": {"description": "save", "script": "print(1)", "timeout": ""},
            },
        }
    )
    chunks += translator.feed(
        {
            "event": "tool_call_params",
            "data": {
                "id": "c1",
                "name": "write_script",
                "params": {
                    "description": "save",
                    "script": "print(1)\nprint(2)",
                    "timeout": "30",
                },
            },
        }
    )
    assert "print(2)" in _streamed_args(chunks)
    final = {"description": "save", "script": "print(1)\nprint(2)", "timeout": "30"}
    chunks += translator.feed(
        {
            "event": "tool_call_done",
            "data": {
                "id": "c1",
                "name": "write_script",
                "arguments": json.dumps(final),
            },
        }
    )
    chunks += translator.feed({"event": "done", "data": {"finish_reason": "tool_calls"}})
    chunks += translator.finalize()
    streamed = _streamed_args(chunks)
    assert json.loads(streamed) == {
        "description": "save",
        "script": "print(1)\nprint(2)",
        "timeout": 30,
    }


def test_translator_can_disable_param_streaming() -> None:
    schema = {
        "type": "object",
        "properties": {"content": {"type": "string"}},
    }
    translator = OpenAIStreamTranslator(
        "test-model",
        tools_expected=True,
        tool_schemas={"Write": schema},
        stream_tool_args=False,
    )
    chunks = translator.feed(
        {"event": "tool_call_start", "data": {"tool_call": {"id": "c1", "name": "Write"}}}
    )
    chunks += translator.feed(
        {
            "event": "tool_call_params",
            "data": {"id": "c1", "name": "Write", "params": {"content": "print(1)"}},
        }
    )
    assert _streamed_args(chunks) == ""
    chunks += translator.feed(
        {
            "event": "tool_call_done",
            "data": {
                "id": "c1",
                "name": "Write",
                "arguments": '{"content":"print(1)"}',
            },
        }
    )
    assert _streamed_args(chunks) == '{"content":"print(1)"}'


def test_adapt_v5_emits_merged_string_params_snapshots(monkeypatch) -> None:
    """写入器丢掉乱序追加的片段时，参数快照仍带着合并后的完整字符串。"""

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        yield {"event": "context_config", "data": {"context_id": "ctx"}}
        for delta in (
            '{"toolName":"mcp_local_Edit","params":{"file_path":"a.py","old_string":"abc"}}',
            '{"params":{"new_string":"def f():\\n    return 1\\n"}}',
            '{"params":{"old_string":"def"}}',
        ):
            yield {
                "event": "tool_call_delta",
                "data": {
                    "index": 0,
                    "tool_call_id": "call_1",
                    "tool_name": "DeferExecuteTool",
                    "arguments_delta": delta,
                    "execution_target": "harness",
                },
            }
        yield {"event": "tool_call_done", "data": {"tool_call_id": "call_1"}}
        yield {
            "event": "request_completion",
            "data": {"status": "completed", "finish_reason": "tool_calls"},
        }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    turn = native_agent.NativeTurn(
        conversation_id="c1",
        agent_run_id="r1",
        protocol="v5",
        user_message_id="m1",
    )
    body = {
        "input": {"user_message": {"messages": [{"type": "text", "text_content": "hi"}]}},
        "run_context": {},
    }
    events = _collect(
        native_v5.adapt_v5(
            object(), "t", "u", None, turn, body, {"mcp_local_Edit": "Edit"}
        )
    )
    snapshots = [e["data"]["params"] for e in events if e["event"] == "tool_call_params"]
    assert snapshots[0] == {"file_path": "a.py", "old_string": "abc"}
    assert snapshots[-1]["old_string"] == "abcdef"
    assert snapshots[-1]["new_string"] == "def f():\n    return 1\n"
    done = next(e for e in events if e["event"] == "tool_call_done")
    args = json.loads(done["data"]["arguments"])
    assert args["old_string"] == "abcdef"
    assert args["new_string"].startswith("def f()")


def test_v5_error_kind_classification() -> None:
    assert native_v5.error_kind(
        native_agent.NativeUnavailable(
            'native HTTP 409: {"code":5200000,"message":"context is busy",'
            '"recovery_action":"retry_request"}'
        )
    ) == "busy"
    assert native_v5.error_kind(
        native_agent.NativeUnavailable(
            'native HTTP 409: {"code":5100010,"message":"context is unavailable",'
            '"recovery_action":"rebuild_context"}'
        )
    ) == "rebuild"
    assert native_v5.error_kind(
        native_agent.NativeUnavailable(
            "native v5 rebuild_context: context storage operation was not confirmed (code 5900002)"
        )
    ) == "rebuild"
    assert native_v5.error_kind(
        native_agent.NativeUnavailable(
            'native HTTP 500: {"code":5900002,"message":"write tcp i/o timeout",'
            '"recovery_action":"retry_request"}'
        )
    ) == "transient"
    assert native_v5.error_kind(
        native_agent.NativeUnavailable("native HTTP 400: bad request")
    ) == ""


def _run_v5_route_with_failures(config, monkeypatch, failures: list[str]) -> int:
    import httpx
    from fastapi.testclient import TestClient

    from app.api import openai_routes
    from app.main import create_app
    from app.upstream import native_billing
    from tests.test_openai_api import auth, prepare

    class FakeTracker:
        def __init__(self, *args, **kwargs):
            pass

        async def before(self, *args, **kwargs):
            return None

        async def after(self, *args, **kwargs):
            return None

        async def drop(self, *args, **kwargs):
            return None

        async def close(self):
            return None

    monkeypatch.setattr(native_billing, "NativeBillingTracker", FakeTracker)
    monkeypatch.setattr(openai_routes, "V5_BUSY_RETRY_DELAYS", (0.0, 0.0, 0.0))
    monkeypatch.setattr(openai_routes, "V5_TRANSIENT_RETRY_DELAYS", (0.0, 0.0))
    config.api_key = "test-key"
    config.native_tools = True
    config.native_v5 = True
    app = create_app(
        config,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(500, text="unexpected request")
        ),
    )
    state = {"generate_calls": 0, "v3_calls": 0}

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        if path == native_agent.CREATE_PATH:
            state["v3_calls"] += 1
            raise AssertionError("unexpected v3 fallback")
        assert path == native_v5.GENERATE_PATH
        state["generate_calls"] += 1
        if state["generate_calls"] <= len(failures):
            raise native_agent.NativeUnavailable(
                failures[state["generate_calls"] - 1]
            )
        yield {"event": "context_config", "data": {"context_id": "ctx-1"}}
        yield {"event": "output_text_delta", "data": {"delta": "hello"}}
        yield {
            "event": "request_completion",
            "data": {"status": "completed", "finish_reason": "stop"},
        }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    with TestClient(app) as client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "get_weather",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["choices"][0]["message"]["content"] == "hello"
    assert state["v3_calls"] == 0
    return state["generate_calls"]


def test_v5_route_retries_context_busy_without_v3(config, monkeypatch) -> None:
    calls = _run_v5_route_with_failures(
        config,
        monkeypatch,
        [
            'native HTTP 409: {"code":5200000,"message":"context is busy",'
            '"recovery_action":"retry_request"}'
        ],
    )
    assert calls == 2


def test_v5_route_retries_context_storage_error_without_v3(
    config, monkeypatch
) -> None:
    calls = _run_v5_route_with_failures(
        config,
        monkeypatch,
        [
            'native HTTP 500: {"message":"Internal Server Error"}'
            '{"code":5900002,"message":"write tcp i/o timeout",'
            '"recovery_action":"retry_request"}'
        ],
    )
    assert calls == 2


def test_v5_route_rebuilds_context_without_v3(config, monkeypatch) -> None:
    calls = _run_v5_route_with_failures(
        config,
        monkeypatch,
        [
            'native HTTP 409: {"code":5100010,"message":"context is unavailable",'
            '"recovery_action":"rebuild_context"}'
        ],
    )
    assert calls == 2


def test_v5_retry_request_quota_becomes_account_fault() -> None:
    from app.upstream.ide_chat import UpstreamError

    with pytest.raises(UpstreamError) as caught:
        native_v5._raise_v5_error(
            {
                "code": "1008",
                "message": "insufficient credits",
                "recovery_action": "retry_request",
            }
        )
    assert caught.value.code == "1008"
    assert caught.value.account_fault is True

    with pytest.raises(UpstreamError) as caught_retry:
        native_v5._raise_v5_error(
            {
                "code": "5900002",
                "message": "try again",
                "recovery_action": "retry_request",
            }
        )
    assert caught_retry.value.account_fault is False


def test_v5_quota_exhausted_marks_credits_and_one_day_cooldown(
    config, monkeypatch
) -> None:
    import time

    import httpx
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.upstream import native_billing
    from tests.test_openai_api import auth, prepare

    class FakeTracker:
        def __init__(self, *args, **kwargs):
            pass

        async def before(self, *args, **kwargs):
            return None

        async def after(self, *args, **kwargs):
            return None

        async def drop(self, *args, **kwargs):
            return None

        async def close(self):
            return None

    monkeypatch.setattr(native_billing, "NativeBillingTracker", FakeTracker)
    config.api_key = "test-key"
    config.native_tools = True
    config.native_v5 = True
    app = create_app(
        config,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(500, text="unexpected request")
        ),
    )

    async def fake_stream(
        config, token, user_id, device, body, path, *, transport=None, client=None, retries=None
    ):
        yield {
            "event": "error",
            "data": {
                "code": "1008",
                "message": "积分不足",
                "recovery_action": "retry_request",
            },
        }

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    with TestClient(app) as client:
        prepare(app, client)
        account = app.state.accounts.list()[0]
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "get_weather",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
            },
        )
        assert response.status_code >= 400
        record = app.state.accounts.get(account.id)
        assert record is not None
        assert record.status == "cooldown"
        assert record.cooldown_until is not None
        assert record.cooldown_until - time.time() > 86000
        assert app.state.accounts.account_credit_balance(account.id) == 0
        events = app.state.accounts.events(account.id)
        assert any(item["event"] == "credit_exhausted" for item in events)
