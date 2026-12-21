"""V5 减少整段重放的两处改动：追加用户消息时在原上下文续接；必须新建上下文时带上历史。"""
from __future__ import annotations

import dataclasses
import json
import uuid
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.db import Database
from app.upstream import native_agent, native_v5
from tests.test_openai_api import prepare

REMINDER = (
    "The user hasn't heard from you in a while. As you continue, keep them updated "
    "when there's something to tell."
)
TOOLS = [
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
]
FIRST = [{"role": "user", "content": "weather in Paris?"}]


class _NoBilling:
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


def _history(history_id: str, source: str, raw_messages: list) -> dict:
    return {
        "event": "history",
        "data": {
            "history": {
                "history_id": history_id,
                "source": source,
                "messages": json.dumps(
                    {"raw_messages": raw_messages}, ensure_ascii=False
                ),
            }
        },
    }


def _tool_call_stream() -> list[dict]:
    """模型发起一个交给客户端执行的工具调用。"""

    return [
        {"event": "context_config", "data": {"context_id": "ctx-1"}},
        _history(
            "h1",
            "user_input",
            [{"role": "user", "content": [{"type": "text", "text": FIRST[0]["content"]}]}],
        ),
        {
            "event": "tool_call_delta",
            "data": {
                "index": 0,
                "tool_call_id": "call_weather",
                "tool_name": "DeferExecuteTool",
                "arguments_delta": (
                    '{"toolName":"mcp_local_get_weather","params":{"city":"Paris"}}'
                ),
                "execution_target": "harness",
            },
        },
        {"event": "tool_call_done", "data": {"tool_call_id": "call_weather"}},
        _history(
            "h2",
            "llm_default",
            [
                {
                    "role": "assistant",
                    "content": [],
                    "tool_calls": [
                        {"id": "call_weather", "function_call": {"name": "DeferExecuteTool"}}
                    ],
                }
            ],
        ),
        {
            "event": "request_completion",
            "data": {"status": "completed", "finish_reason": "tool_calls"},
        },
    ]


def _text_stream(context_id: str, text: str, history_ids=("h1", "h2")) -> list[dict]:
    """模型用一段文字回答，上下游各记一条历史。"""

    return [
        {"event": "context_config", "data": {"context_id": context_id}},
        _history(
            history_ids[0],
            "user_input",
            [{"role": "user", "content": [{"type": "text", "text": FIRST[0]["content"]}]}],
        ),
        {"event": "output_text_delta", "data": {"delta": text}},
        _history(
            history_ids[1],
            "llm_default",
            [
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": text}],
                }
            ],
        ),
        {
            "event": "request_completion",
            "data": {"status": "completed", "finish_reason": "stop"},
        },
    ]


def _app(config, monkeypatch, streams):
    """streams：按调用顺序给出每次上游请求应返回的事件列表。"""

    from app.main import create_app
    from app.upstream import native_billing

    monkeypatch.setattr(native_billing, "NativeBillingTracker", _NoBilling)
    config.api_key = "test-key"
    config.native_tools = True
    config.native_v5 = True
    app = create_app(
        config,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(500, text="unexpected request")
        ),
    )
    bodies: list[dict] = []

    async def fake_stream(
        config, token, user_id, device, body, path, **kwargs
    ):
        # V5 路径传来的是序列化后的字节
        bodies.append(json.loads(body) if isinstance(body, bytes) else body)
        for event in streams[len(bodies) - 1]:
            yield event

    monkeypatch.setattr(native_agent, "stream_native", fake_stream)
    return app, bodies


def _post(client, config, messages, extra_headers=None):
    return client.post(
        "/v1/chat/completions",
        headers={**{"Authorization": "Bearer test-key"}, **(extra_headers or {})},
        json={"model": "ide-test-model", "messages": messages, "tools": TOOLS},
    )


def _sessions(app) -> list[native_agent.NativeSession]:
    store = native_agent.NativeSessionStore(app.state.accounts.db)
    with app.state.accounts.db.read() as conn:
        rows = conn.execute("SELECT * FROM native_sessions").fetchall()
    return [store._row(row) for row in rows]


def _request(headers=None) -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "query_string": b"",
            "headers": [
                (name.lower().encode(), value.encode())
                for name, value in (headers or {}).items()
            ],
        }
    )


# ---------------------------------------------------------------- 单元测试
def test_followup_user_messages_only_accepts_user_messages() -> None:
    session = SimpleNamespace(pending=[{"id": "call_1"}])
    reminder = {"role": "user", "content": REMINDER}
    result = {"role": "tool", "tool_call_id": "call_1", "content": "18 C"}
    assert native_agent.followup_user_messages(
        session,
        [
            {"role": "assistant", "content": None},
            result,
            {"role": "user", "content": ""},
            reminder,
        ],
    ) == [reminder]
    # 追加的内容里还有助手消息：和上游已有的上下文对不上，不能续接
    assert (
        native_agent.followup_user_messages(
            session,
            [result, reminder, {"role": "assistant", "content": "ok"}],
        )
        == []
    )
    # 工具结果之后没有新的用户消息，或者根本没有待回灌的调用
    assert native_agent.followup_user_messages(session, [result]) == []
    assert (
        native_agent.followup_user_messages(SimpleNamespace(pending=[]), [result, reminder])
        == []
    )


def test_v5_carry_plan_needs_the_source_last_turn_in_the_request() -> None:
    from app.api.openai_routes import _v5_carry_plan

    def source(pending, assistant_text):
        histories = [
            {
                "history_id": "h1",
                "source": "user_input",
                "messages": json.dumps(
                    {"raw_messages": [{"role": "user", "content": "weather in Paris?"}]}
                ),
            },
            {
                "history_id": "h2",
                "source": "llm_default",
                "messages": json.dumps(
                    {
                        "raw_messages": [
                            {
                                "role": "assistant",
                                "content": [{"type": "text", "text": assistant_text}],
                                "tool_calls": [
                                    {"id": "call_1", "function_call": {"name": "DeferExecuteTool"}}
                                ]
                                if pending
                                else [],
                            }
                        ]
                    }
                ),
            },
        ]
        return SimpleNamespace(
            pending=pending,
            histories=histories,
            history_ids=["h1", "h2"],
            conversation_key="k",
            conversation_id="c",
            updated_at=1,
        )

    settled = source([], "It is sunny.")
    messages = [
        {"role": "user", "content": "weather in Paris?"},
        {"role": "assistant", "content": "It is sunny."},
        {"role": "user", "content": "and tomorrow?"},
    ]
    chosen, new_messages = _v5_carry_plan([settled], messages)
    assert chosen is settled
    assert new_messages == [{"role": "user", "content": "and tomorrow?"}]

    # 还有未回灌的调用：按调用 id 找到那一轮，之后的内容（结果与新消息）都要带
    waiting = source([{"id": "call_1"}], "")
    pending_messages = [
        {"role": "user", "content": "weather in Paris?"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call_1", "function": {"name": "get_weather"}}],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "18 C"},
        {"role": "user", "content": REMINDER},
    ]
    chosen, new_messages = _v5_carry_plan([waiting], pending_messages)
    assert chosen is waiting
    assert [item["role"] for item in new_messages] == ["tool", "user"]

    # 最后一轮在请求里找不到，或者开头的用户消息对不上：不能带
    assert _v5_carry_plan([settled], messages[:1]) is None
    renamed = [dict(messages[0], content="tell me a joke")] + messages[1:]
    assert _v5_carry_plan([settled], renamed) is None
    assert _v5_carry_plan([source([], "It is sunny.")], []) is None


def test_conversation_family_is_independent_of_model() -> None:
    from app.api.openai_routes import (
        _conversation_family,
        _conversation_key,
        _model_key,
        ChatRequest,
    )

    def payload(model, text="weather in Paris?"):
        return ChatRequest(model=model, messages=[{"role": "user", "content": text}])

    request = _request()
    first, second = payload("ide-model-a"), payload("ide-model-b")
    assert _conversation_family(first, request) == _conversation_family(second, request)
    assert _conversation_key(first, request)[0] != _conversation_key(second, request)[0]
    assert _conversation_family(
        payload("ide-model-a", "hello"), request
    ) != _conversation_family(first, request)
    assert _conversation_family(first, request).startswith("explicit:") is False

    explicit = _request({"x-conversation-id": "11111111-2222-3333-4444-555555555555"})
    assert _conversation_family(first, explicit) == _conversation_family(second, explicit)
    assert _conversation_family(first, explicit).startswith("explicit:")
    assert _model_key("ide-Model__max") == "ide-model"
    assert _model_key("ide-model:1m") == "ide-model"


def test_session_store_lists_sessions_of_the_same_family(tmp_path) -> None:
    db = Database(tmp_path / "family.db")
    db.migrate()
    store = native_agent.NativeSessionStore(db)
    for index, (key, family, model) in enumerate(
        [("k1", "f1", "m1"), ("k2", "f1", "m2"), ("k3", "f2", "m1")]
    ):
        store.save(
            native_agent.NativeSession(
                conversation_key=key,
                conversation_id="c%d" % index,
                account_id="a1",
                protocol="v5",
                context_id="ctx",
                history_ids=["h1"],
                histories=[{"history_id": "h1", "messages": "{}"}],
                family=family,
                model=model,
            )
        )
    assert [item.conversation_id for item in store.list_family("f1")] == ["c1", "c0"]
    assert [item.conversation_id for item in store.list_family("f2")] == ["c2"]
    assert store.list_family("") == []
    saved = store.get("k2", "c1")
    assert (saved.family, saved.model) == ("f1", "m2")


# ---------------------------------------------------------------- 路由测试
def test_v5_route_continues_with_followup_instruction(config, monkeypatch) -> None:
    """工具结果和进度提醒一起到达：在原上下文里续接，提醒随工具结果一并发出。"""
    app, bodies = _app(
        config,
        monkeypatch,
        [
            _tool_call_stream(),
            _text_stream("ctx-1", "Still working on it.", ("h3", "h4")),
        ],
    )
    with TestClient(app) as client:
        prepare(app, client)
        first = _post(client, config, FIRST)
        assert first.status_code == 200, first.text
        call = first.json()["choices"][0]["message"]["tool_calls"][0]
        second = _post(
            client,
            config,
            FIRST
            + [
                {"role": "assistant", "content": None, "tool_calls": [call]},
                {"role": "tool", "tool_call_id": call["id"], "content": "18 C, clear"},
                {"role": "user", "content": REMINDER},
            ],
        )
        assert second.status_code == 200, second.text
        assert second.json()["choices"][0]["message"]["content"] == "Still working on it."

    assert len(bodies) == 2
    body = bodies[1]
    assert body["context_id"] == "ctx-1"
    assert "run_context" not in body
    results = body["input"]["tool_results"]["results"]
    assert [item["tool_call_id"] for item in results] == [call["id"]]
    assert results[0]["content"] == "18 C, clear"
    text = body["input"]["user_message"]["messages"][0]["text_content"]
    assert REMINDER in text


def test_v5_route_keeps_replaying_when_followup_is_not_only_user_messages(
    config, monkeypatch
) -> None:
    """追加的内容里有助手消息时和上游上下文对不上，仍然整段重放。"""
    app, bodies = _app(
        config,
        monkeypatch,
        [_tool_call_stream(), _text_stream("ctx-2", "Done.")],
    )
    with TestClient(app) as client:
        prepare(app, client)
        call = _post(client, config, FIRST).json()["choices"][0]["message"]["tool_calls"][0]
        response = _post(
            client,
            config,
            FIRST
            + [
                {"role": "assistant", "content": None, "tool_calls": [call]},
                {"role": "tool", "tool_call_id": call["id"], "content": "18 C, clear"},
                {"role": "user", "content": REMINDER},
                {"role": "assistant", "content": "Sure."},
            ],
        )
        assert response.status_code == 200, response.text

    body = bodies[1]
    assert "context_id" not in body
    assert body["input"]["user_message"]["messages"][0]["text_content"].endswith(
        native_v5.TOOL_PROTOCOL_RULE.strip()
    )


def test_v5_route_switch_model_carries_history_into_new_context(config, monkeypatch) -> None:
    """切换模型后会话键变了：找到旧模型的会话，把它的历史带进新上下文。"""
    app, bodies = _app(
        config,
        monkeypatch,
        [_text_stream("ctx-1", "It is sunny."), _text_stream("ctx-2", "Bring an umbrella.", ("h3", "h4"))],
    )
    with TestClient(app) as client:
        prepare(app, client)
        assert _post(client, config, FIRST).status_code == 200
        (current,) = _sessions(app)
        assert current.family and current.model == "ide-test-model"
        # 把这条会话挪到另一个会话键下，相当于它是切换模型之前的那个模型留下的
        store = native_agent.NativeSessionStore(app.state.accounts.db)
        previous = dataclasses.replace(
            current, conversation_key="previous-model-key", model="ide-previous-model"
        )
        store.clear(current.conversation_key, current.conversation_id)
        store.save(previous)
        second = _post(
            client,
            config,
            FIRST
            + [
                {"role": "assistant", "content": "It is sunny."},
                {"role": "user", "content": "and tomorrow?"},
            ],
        )
        assert second.status_code == 200, second.text
        assert second.json()["choices"][0]["message"]["content"] == "Bring an umbrella."
        (saved,) = _sessions(app)

    body = bodies[1]
    assert "context_id" not in body
    assert body["history_id_list"] == ["h1", "h2"]
    assert [item["history_id"] for item in body["histories"]] == ["h1", "h2"]
    prompt = body["input"]["user_message"]["messages"][0]["text_content"]
    assert "and tomorrow?" in prompt
    assert "weather in Paris?" not in prompt
    # 旧会话已被新上下文取代；新会话记在当前的会话键下
    assert store.get("previous-model-key", previous.conversation_id) is None
    assert saved.conversation_key == current.conversation_key
    assert (saved.family, saved.model) == (current.family, "ide-test-model")
    # 新上下文的历史 = 带过来的旧条目 + 新上下文自己产生的条目
    assert saved.history_ids == ["h1", "h2", "h3", "h4"]


def test_v5_route_does_not_resume_a_context_built_for_another_model(
    config, monkeypatch
) -> None:
    """显式会话号跨模型不变：旧模型的上下文不能续接，要带着历史新建。"""
    app, bodies = _app(
        config,
        monkeypatch,
        [_text_stream("ctx-1", "It is sunny."), _text_stream("ctx-2", "Bring an umbrella.", ("h3", "h4"))],
    )
    session_header = {"x-conversation-id": "11111111-2222-3333-4444-555555555555"}
    with TestClient(app) as client:
        prepare(app, client)
        assert _post(client, config, FIRST, session_header).status_code == 200
        (current,) = _sessions(app)
        store = native_agent.NativeSessionStore(app.state.accounts.db)
        store.save(dataclasses.replace(current, model="ide-previous-model"))
        second = _post(
            client,
            config,
            FIRST
            + [
                {"role": "assistant", "content": "It is sunny."},
                {"role": "user", "content": "and tomorrow?"},
            ],
            session_header,
        )
        assert second.status_code == 200, second.text

    body = bodies[1]
    assert "context_id" not in body
    assert [item["history_id"] for item in body["histories"]] == ["h1", "h2"]


def test_v5_route_rebuild_after_followup_continue_replays(config, monkeypatch) -> None:
    """续接那一轮只出了思考：同一请求内重建时按老办法整段重放，不在原上下文里重发。"""
    reasoning_only = [
        {"event": "reasoning_delta", "data": {"delta": "let me think"}},
        {
            "event": "request_completion",
            "data": {"status": "completed", "finish_reason": "stop"},
        },
    ]
    app, bodies = _app(
        config,
        monkeypatch,
        [_tool_call_stream(), reasoning_only, _text_stream("ctx-2", "Done.")],
    )
    with TestClient(app) as client:
        prepare(app, client)
        call = _post(client, config, FIRST).json()["choices"][0]["message"]["tool_calls"][0]
        response = _post(
            client,
            config,
            FIRST
            + [
                {"role": "assistant", "content": None, "tool_calls": [call]},
                {"role": "tool", "tool_call_id": call["id"], "content": "18 C, clear"},
                {"role": "user", "content": REMINDER},
            ],
        )
        assert response.status_code == 200, response.text
        assert response.json()["choices"][0]["message"]["content"] == "Done."

    assert len(bodies) == 3
    assert bodies[1]["context_id"] == "ctx-1"
    assert "context_id" not in bodies[2]
    assert REMINDER in bodies[2]["input"]["user_message"]["messages"][0]["text_content"]


def test_v5_route_switch_can_be_turned_off(config, monkeypatch) -> None:
    """关闭后恢复原来的做法：追加消息时整段重放。"""
    config.native_v5_followup_continue = False
    app, bodies = _app(
        config, monkeypatch, [_tool_call_stream(), _text_stream("ctx-2", "Done.")]
    )
    with TestClient(app) as client:
        prepare(app, client)
        call = _post(client, config, FIRST).json()["choices"][0]["message"]["tool_calls"][0]
        response = _post(
            client,
            config,
            FIRST
            + [
                {"role": "assistant", "content": None, "tool_calls": [call]},
                {"role": "tool", "tool_call_id": call["id"], "content": "18 C, clear"},
                {"role": "user", "content": REMINDER},
            ],
        )
        assert response.status_code == 200, response.text

    assert "context_id" not in bodies[1]
    assert REMINDER in bodies[1]["input"]["user_message"]["messages"][0]["text_content"]


@pytest.mark.parametrize("enabled", [True, False])
def test_v5_route_without_history_source_replays_as_before(
    config, monkeypatch, enabled
) -> None:
    """没有可带的历史（例如新对话的第一轮之后紧跟新消息）时，仍然整段重放。"""
    config.native_v5_carry_history = enabled
    app, bodies = _app(
        config,
        monkeypatch,
        [_text_stream("ctx-1", "It is sunny."), _text_stream("ctx-2", "Maybe rain.")],
    )
    with TestClient(app) as client:
        prepare(app, client)
        assert _post(client, config, FIRST).status_code == 200
        with app.state.accounts.db.tx() as conn:
            conn.execute("DELETE FROM native_sessions")
        response = _post(
            client,
            config,
            FIRST
            + [
                {"role": "assistant", "content": "It is sunny."},
                {"role": "user", "content": "and tomorrow?"},
            ],
        )
        assert response.status_code == 200, response.text

    body = bodies[1]
    assert "context_id" not in body
    assert "histories" not in body
    prompt = body["input"]["user_message"]["messages"][0]["text_content"]
    assert "weather in Paris?" in prompt and "and tomorrow?" in prompt
