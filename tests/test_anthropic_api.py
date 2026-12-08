from __future__ import annotations

import json
import time

import httpx
from fastapi.testclient import TestClient

from app.accounts.models import build_device
from app.api import anthropic_routes
from app.main import create_app
from tests.conftest import make_jwt


def sse(*events: tuple[str, dict]) -> bytes:
    out: list[str] = []
    for name, data in events:
        out.append(f"event: {name}")
        out.append("data: " + json.dumps(data, ensure_ascii=False))
        out.append("")
    return ("\n".join(out) + "\n").encode("utf-8")


def parse_stream(text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in text.split("\n\n"):
        lines = [line for line in block.splitlines() if line.strip()]
        if len(lines) < 2:
            continue
        name = lines[0][len("event: ") :]
        data = json.loads(lines[1][len("data: ") :])
        events.append((name, data))
    return events


def make_client(config, content: bytes):
    config.api_key = "test-key"
    config.native_tools = False

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/llm_raw_chat"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=content,
            )
        return httpx.Response(500, text="unexpected request")

    app = create_app(config, transport=httpx.MockTransport(handler))
    return app, TestClient(app)


def prepare(app) -> str:
    store = app.state.accounts
    token = make_jwt({"data": {"id": "user-1"}, "exp": 4102444800})
    record, _ = store.add_manual(
        token=token,
        user_id="user-1",
        refresh_token="refresh-1",
        token_expires_at=int(time.time()) + 86400,
        device=build_device(),
    )
    app.state.catalog_cache.put(
        "ide",
        {
            "groups": {
                "ide": {
                    "label": "IDE Agent",
                    "functions": ["chat_v3"],
                    "models": [
                        {
                            "config_name": "test-model",
                            "display_name": "Test Model",
                            "provider_models": ["test-model__dev"],
                            "functions": ["chat_v3"],
                            "config_source": 1,
                            "context_window": 100000,
                            "max_context": 100000,
                            "max_output": 64000,
                            "multimodal": False,
                            "max_mode": False,
                            "reasoning": {
                                "supported": True,
                                "levels": ["light", "high"],
                                "default": "high",
                            },
                        }
                    ],
                    "model_count": 1,
                }
            },
            "errors": {},
            "fetched_at": int(time.time()),
            "model_count": 1,
        },
    )
    return record.id


def headers() -> dict[str, str]:
    return {"x-api-key": "test-key"}


# ---------------------------------------------------------------------------
# 请求转换

WEATHER_TOOL = {
    "name": "get_weather",
    "description": "查询城市天气",
    "input_schema": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
}


def test_to_chat_request_maps_tools_and_tool_choice() -> None:
    body = {
        "model": "claude-sonnet",
        "max_tokens": 1024,
        "system": [{"type": "text", "text": "你是助手"}],
        "messages": [{"role": "user", "content": "北京天气"}],
        "tools": [WEATHER_TOOL],
        "tool_choice": {"type": "tool", "name": "get_weather"},
    }
    payload = anthropic_routes.to_chat_request(body)
    assert payload["model"] == "claude-sonnet"
    assert payload["messages"][0] == {"role": "system", "content": "你是助手"}
    assert payload["tools"][0]["function"]["name"] == "get_weather"
    assert payload["tools"][0]["function"]["parameters"]["required"] == ["city"]
    assert payload["tool_choice"] == {
        "type": "function",
        "function": {"name": "get_weather"},
    }
    # max_tokens 上游不读，不往下传
    assert "max_tokens" not in payload


def test_tool_choice_any_and_none() -> None:
    assert anthropic_routes._to_tool_choice({"type": "any"})[0] == "required"
    assert anthropic_routes._to_tool_choice({"type": "none"})[0] == "none"
    assert anthropic_routes._to_tool_choice("auto")[0] == "auto"
    choice, parallel = anthropic_routes._to_tool_choice(
        {"type": "auto", "disable_parallel_tool_use": True}
    )
    assert choice == "auto" and parallel is False


def test_to_chat_request_splits_tool_result_blocks() -> None:
    body = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "查天气"},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "我查一下"},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "get_weather",
                        "input": {"city": "北京"},
                    },
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_1",
                        "content": [{"type": "text", "text": "晴"}],
                    },
                    {"type": "text", "text": "顺便看看上海"},
                ],
            },
        ],
    }
    messages = anthropic_routes.to_chat_request(body)["messages"]
    assert messages[0] == {"role": "user", "content": "查天气"}
    assistant = messages[1]
    assert assistant["content"] == "我查一下"
    assert assistant["tool_calls"][0]["id"] == "toolu_1"
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {
        "city": "北京"
    }
    assert messages[2] == {"role": "tool", "tool_call_id": "toolu_1", "content": "晴"}
    assert messages[3] == {"role": "user", "content": "顺便看看上海"}


def test_to_chat_request_converts_base64_image() -> None:
    body = {
        "model": "m",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "看图"},
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": "AAA",
                        },
                    },
                ],
            }
        ],
    }
    content = anthropic_routes.to_chat_request(body)["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "看图"}
    assert content[1]["image_url"]["url"] == "data:image/png;base64,AAA"


def test_count_tokens_is_local_estimate() -> None:
    body = {
        "model": "m",
        "system": "你是助手",
        "messages": [{"role": "user", "content": "你好"}],
        "tools": [WEATHER_TOOL],
    }
    tokens = anthropic_routes.estimate_tokens(body)
    assert tokens > 0
    # 粗略估算：字符数 / 4，不会返回 0
    assert (
        anthropic_routes.estimate_tokens(
            {"messages": [{"role": "user", "content": "a" * 400}]}
        )
        == 100
    )
    assert anthropic_routes.estimate_tokens({"messages": []}) == 1


# ---------------------------------------------------------------------------
# 流式编码器


def test_encoder_emits_anthropic_event_sequence() -> None:
    encoder = anthropic_routes.AnthropicStreamEncoder("test-model")
    chunks: list[str] = []
    chunks.extend(encoder.start())
    chunks.extend(encoder.feed({"choices": [{"delta": {"role": "assistant"}}]}))
    chunks.extend(encoder.feed({"choices": [{"delta": {"content": "你好"}}]}))
    chunks.extend(
        encoder.feed(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "get_weather",
                                        "arguments": "",
                                    },
                                }
                            ]
                        }
                    }
                ]
            }
        )
    )
    chunks.extend(
        encoder.feed(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "function": {
                                        "arguments": '{"city":"北京"}'
                                    },
                                }
                            ]
                        }
                    }
                ]
            }
        )
    )
    chunks.extend(
        encoder.feed(
            {
                "choices": [{"delta": {}, "finish_reason": "tool_calls"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }
        )
    )
    chunks.extend(encoder.finish())

    events = parse_stream("".join(chunks))
    names = [name for name, _data in events]
    assert names == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    assert events[1][1]["content_block"] == {"type": "text", "text": ""}
    assert events[2][1]["delta"] == {"type": "text_delta", "text": "你好"}
    tool_start = events[4][1]["content_block"]
    assert tool_start == {
        "type": "tool_use",
        "id": "call_1",
        "name": "get_weather",
        "input": {},
    }
    assert events[5][1]["delta"] == {
        "type": "input_json_delta",
        "partial_json": '{"city":"北京"}',
    }
    assert events[7][1]["delta"]["stop_reason"] == "tool_use"
    assert events[7][1]["usage"] == {
        "input_tokens": 10,
        "output_tokens": 5,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "service_tier": "standard",
    }


def test_usage_payload_matches_anthropic_contract() -> None:
    usage = anthropic_routes._usage_payload(
        {
            "prompt_tokens": 1000,
            "completion_tokens": 200,
            "cache_read_input_tokens": 800,
            "cache_creation_input_tokens": 50,
            "completion_tokens_details": {"reasoning_tokens": 120},
        }
    )
    assert usage == {
        # Anthropic 的输入只算未命中的部分，三层相加才等于总输入
        "input_tokens": 200,
        "output_tokens": 200,
        "cache_creation_input_tokens": 50,
        "cache_read_input_tokens": 800,
        "service_tier": "standard",
        "output_tokens_details": {"thinking_tokens": 120},
    }


def test_encoder_emits_error_event_and_stops() -> None:
    encoder = anthropic_routes.AnthropicStreamEncoder("test-model")
    chunks = encoder.start()
    chunks.extend(
        encoder.feed({"error": {"message": "upstream exploded", "type": "x"}})
    )
    assert encoder.finish() == []
    events = parse_stream("".join(chunks))
    assert events[-1][0] == "error"
    assert events[-1][1]["error"]["message"] == "upstream exploded"


# ---------------------------------------------------------------------------
# 端到端


def test_messages_non_stream_returns_anthropic_text(config) -> None:
    content = sse(
        ("output", {"response": "你好"}),
        ("done", {"finish_reason": "stop"}),
    )
    app, client = make_client(config, content)
    with client:
        prepare(app)
        response = client.post(
            "/v1/messages",
            headers=headers(),
            json={
                "model": "ide-test-model",
                "max_tokens": 100,
                "messages": [{"role": "user", "content": "打个招呼"}],
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["type"] == "message"
        assert body["role"] == "assistant"
        assert body["content"] == [{"type": "text", "text": "你好"}]
        assert body["stop_reason"] == "end_turn"
        assert body["usage"]["output_tokens"] >= 0


def test_messages_non_stream_returns_tool_use(config) -> None:
    content = sse(
        (
            "output",
            {
                "tool_calls": [
                    {
                        "id": "call_1",
                        "function": {
                            "name": "get_weather",
                            "arguments": '{"city":"北京"}',
                        },
                    }
                ]
            },
        ),
        ("done", {"finish_reason": "tool_calls"}),
    )
    app, client = make_client(config, content)
    with client:
        prepare(app)
        response = client.post(
            "/v1/messages",
            headers=headers(),
            json={
                "model": "ide-test-model",
                "max_tokens": 100,
                "messages": [{"role": "user", "content": "北京天气"}],
                "tools": [WEATHER_TOOL],
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        tool_use = next(item for item in body["content"] if item["type"] == "tool_use")
        assert tool_use["id"] == "call_1"
        assert tool_use["name"] == "get_weather"
        assert tool_use["input"] == {"city": "北京"}
        assert body["stop_reason"] == "tool_use"


def test_messages_stream_emits_anthropic_events(config) -> None:
    content = sse(
        ("output", {"response": "你好"}),
        ("done", {"finish_reason": "stop"}),
    )
    app, client = make_client(config, content)
    with client:
        prepare(app)
        response = client.post(
            "/v1/messages",
            headers=headers(),
            json={
                "model": "ide-test-model",
                "max_tokens": 100,
                "stream": True,
                "messages": [{"role": "user", "content": "打个招呼"}],
            },
        )
        assert response.status_code == 200, response.text
        assert response.headers.get("x-trae-session-id")
        events = parse_stream(response.text)
    names = [name for name, _data in events]
    assert names[0] == "message_start"
    assert names[-1] == "message_stop"
    text = "".join(
        data["delta"]["text"]
        for name, data in events
        if name == "content_block_delta"
        and data["delta"].get("type") == "text_delta"
    )
    assert text == "你好"
    delta = next(data for name, data in events if name == "message_delta")
    assert delta["delta"]["stop_reason"] == "end_turn"
    # Anthropic 流不用 data: [DONE]
    assert "[DONE]" not in response.text


def test_messages_without_account_returns_anthropic_error(config) -> None:
    content = sse(("output", {"response": "hi"}), ("done", {"finish_reason": "stop"}))
    app, client = make_client(config, content)
    with client:
        response = client.post(
            "/v1/messages",
            headers=headers(),
            json={
                "model": "ide-test-model",
                "max_tokens": 10,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code == 503
    body = response.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "overloaded_error"


def test_count_tokens_endpoint(config) -> None:
    content = sse(("output", {"response": "hi"}), ("done", {"finish_reason": "stop"}))
    app, client = make_client(config, content)
    with client:
        response = client.post(
            "/v1/messages/count_tokens",
            headers=headers(),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "你好"}],
            },
        )
    assert response.status_code == 200
    assert response.json()["input_tokens"] > 0


def test_messages_rejects_invalid_key(config) -> None:
    content = sse(("output", {"response": "hi"}), ("done", {"finish_reason": "stop"}))
    app, client = make_client(config, content)
    with client:
        response = client.post(
            "/v1/messages",
            headers={"x-api-key": "wrong"},
            json={
                "model": "ide-test-model",
                "max_tokens": 10,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code == 401
    assert response.json()["error"]["type"] == "authentication_error"


def test_count_tokens_counts_cjk_per_char(config) -> None:
    content = sse(("output", {"response": "hi"}), ("done", {"finish_reason": "stop"}))
    app, client = make_client(config, content)
    with client:
        response = client.post(
            "/v1/messages/count_tokens",
            headers=headers(),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "你好世界" * 50}],
            },
        )
    assert response.status_code == 200
    # 200 个汉字接近 200 token；按 4 字符 1 token 会低估到 50，
    # Claude Code 靠这个值判断上下文余量。
    assert response.json()["input_tokens"] >= 200


def test_encoder_truncates_at_max_tokens() -> None:
    encoder = anthropic_routes.AnthropicStreamEncoder("m", max_tokens=2)
    chunks = encoder.start()
    chunks.extend(encoder.feed({"choices": [{"delta": {"content": "abcd"}}]}))
    chunks.extend(encoder.feed({"choices": [{"delta": {"content": "efgh"}}]}))
    assert encoder.feed({"choices": [{"delta": {"content": "ijkl"}}]}) == []
    chunks.extend(encoder.finish())
    events = parse_stream("".join(chunks))
    delta = next(data for name, data in events if name == "message_delta")
    assert delta["delta"]["stop_reason"] == "max_tokens"


def test_messages_stream_first_token_error_returns_http_status(config) -> None:
    content = sse(
        (
            "error",
            {
                "message": (
                    "model service is unavailable Error code: 400 - "
                    '{"code":"InvalidParameter"}'
                )
            },
        )
    )
    app, client = make_client(config, content)
    with client:
        prepare(app)
        response = client.post(
            "/v1/messages",
            headers=headers(),
            json={
                "model": "ide-test-model",
                "max_tokens": 10,
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        # 首字前的错误要落在 HTTP 状态上，客户端才能按官方语义重试
        assert response.status_code == 400
        assert response.json()["error"]["type"] == "invalid_request_error"


def test_messages_records_own_endpoint(config) -> None:
    content = sse(("output", {"response": "hi"}), ("done", {"finish_reason": "stop"}))
    app, client = make_client(config, content)
    with client:
        prepare(app)
        response = client.post(
            "/v1/messages",
            headers=headers(),
            json={
                "model": "ide-test-model",
                "max_tokens": 10,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code == 200, response.text
        with app.state.accounts.db.read() as conn:
            row = conn.execute(
                "SELECT endpoint FROM usage_events ORDER BY id DESC LIMIT 1"
            ).fetchone()
        assert row["endpoint"] == "/v1/messages"


def test_messages_forwards_upstream_headers(config) -> None:
    content = sse(("output", {"response": "hi"}), ("done", {"finish_reason": "stop"}))
    app, client = make_client(config, content)
    with client:
        prepare(app)
        response = client.post(
            "/v1/messages",
            headers=headers(),
            json={
                "model": "ide-test-model",
                "max_tokens": 10,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code == 200, response.text
        # 排障头不能因为翻译层而丢掉（非流式只带 X-Request-Id）
        assert response.headers.get("x-request-id")
