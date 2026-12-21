from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.accounts.models import build_device
from app.api.openai_routes import (
    OpenAIStreamTranslator,
    _REASONING_RANKS,
    _nearest_reasoning_level,
    _preflight_stream,
    _upstream_error_status,
)
from app.main import create_app
from app.upstream.ide_chat import UpstreamError
from app.upstream.model_catalog import openai_effort
from tests.conftest import make_jwt


def sse(*events: tuple[str, dict]) -> bytes:
    out = []
    for name, data in events:
        out.append(f"event: {name}")
        out.append("data: " + json.dumps(data, ensure_ascii=False))
        out.append("")
    return ("\n".join(out) + "\n").encode("utf-8")


def make_client(config, content: bytes, seen: list[dict]):
    config.api_key = config.api_key or "test-key"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/llm_raw_chat"):
            seen.append(json.loads(request.content))
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=content,
            )
        return httpx.Response(500, text="unexpected request")

    app = create_app(config, transport=httpx.MockTransport(handler))
    client = TestClient(app)
    return app, client


def prepare(app, client, *, max_output: int = 64000) -> str:
    store = app.state.accounts
    token = make_jwt({"data": {"id": "user-1"}, "exp": 4102444800})
    record, _ = store.add_manual(
        token=token,
        user_id="user-1",
        refresh_token="refresh-1",
        token_expires_at=int(time.time()) + 86400,
        device=build_device(),
    )
    # 目录是全局快照，播种一次所有账号都能用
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
                            "provider_models": [
                                "test-model__dev",
                                "test-model__max",
                            ],
                            "functions": ["chat_v3"],
                            "config_source": 1,
                            "context_window": 1000000,
                            "max_context": 1000000,
                            "max_output": max_output,
                            "multimodal": False,
                            "max_mode": True,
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


def auth(config):
    config.api_key = "test-key"
    return {"Authorization": "Bearer test-key"}


def test_models_endpoint_returns_openai_compatible_fields(config) -> None:
    app, client = make_client(config, "", [])
    with client:
        prepare(app, client)
        response = client.get("/v1/models", headers=auth(config))

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["object"] == "list"
        entry = next(item for item in body["data"] if item["id"] == "ide-test-model")
        assert set(entry) == {
            "id",
            "object",
            "created",
            "owned_by",
            "name",
            "context_length",
            "context_window",
            "max_output_tokens",
            "architecture",
            "top_provider",
            "supported_parameters",
            "reasoning",
            "endpoints",
        }
        assert entry["object"] == "model"
        assert entry["owned_by"] == "trae"
        assert entry["name"] == "Test Model"
        # 网关按最大上下文工作，对外声明的也是它
        assert entry["context_length"] == 1000000
        assert entry["architecture"]["input_modalities"] == ["text"]
        assert entry["top_provider"]["max_completion_tokens"] == 64000
        assert entry["supported_parameters"] == [
            "parallel_tool_calls",
            "reasoning_effort",
            "tool_choice",
            "tools",
        ]
        assert entry["reasoning"] == {
            "supported": True,
            "supported_efforts": ["low", "high"],
            "default_effort": "high",
        }
        # 账号池编号、内部路由字段和旧的 trae 扩展块都不出网关
        for private in ("account_ids", "provider_models", '"trae":', "functions"):
            assert private not in response.text


@pytest.mark.parametrize("level", ["light", "medium", "high", "extra_high", "xhigh"])
def test_advertised_efforts_resolve_back_to_upstream_levels(level) -> None:
    # 对外声明的写法发回网关后，必须仍落在原来的上游档位上
    assert _nearest_reasoning_level(openai_effort(level, _REASONING_RANKS), [level], "") == level


def test_chat_nonstream_and_stream(config) -> None:
    content = sse(
        ("output", {"response": "Hel"}),
        ("output", {"response": "lo", "reasoning_content": "think"}),
        ("token_usage", {"prompt_tokens": 3, "completion_tokens": 4}),
        ("done", {"finish_reason": "stop"}),
    )
    seen: list[dict] = []
    app, client = make_client(config, content, seen)
    with client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["choices"][0]["message"]["content"] == "Hello"
        assert body["choices"][0]["message"]["reasoning_content"] == "think"
        assert body["choices"][0]["finish_reason"] == "stop"
        # 上游报的输入（3）小于这次请求自身的规模估算，返回客户端的输入按估算抬高
        assert body["usage"]["prompt_tokens"] >= 3
        assert body["usage"]["total_tokens"] == body["usage"]["prompt_tokens"] + 4
        assert response.headers.get("X-Trae-Channel") == "text"
        assert response.headers.get("X-Trae-Conversation-Id")
        assert response.headers.get("X-Trae-After-Compaction") == "0"
        assert seen and seen[0]["model_name"] == "test-model__max"

        stream_response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert stream_response.status_code == 200
        assert stream_response.headers.get("X-Trae-Channel") == "text"
        assert stream_response.headers.get("X-Trae-Conversation-Id")
        text = stream_response.text
        assert '"content": "Hel"' in text
        assert '"content": "lo"' in text
        assert "data: [DONE]" in text


def test_chat_reports_cached_tokens_and_request_id(config) -> None:
    content = sse(
        ("output", {"response": "ok"}),
        (
            "token_usage",
            {
                "prompt_tokens": 100,
                "completion_tokens": 5,
                "cache_read_tokens": 40,
            },
        ),
        ("done", {"finish_reason": "stop"}),
    )
    seen: list[dict] = []
    app, client = make_client(config, content, seen)
    with client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code == 200, response.text
        request_id = response.headers.get("X-Request-Id")
        assert request_id and request_id.startswith("req_")
        body = response.json()
        assert body["usage"]["prompt_tokens_details"]["cached_tokens"] == 40
        # 对外的缓存数也要落到内部账本，否则管理端永远是 0
        events = app.state.api_keys.events()
        assert events and events[0]["request_id"] == request_id
        assert events[0]["cached_tokens"] == 40


def test_chat_usage_input_never_below_request_size(config) -> None:
    """上游报的输入比这次请求自身还小时，返回客户端的输入按请求规模抬高。

    客户端靠输入 token 判断何时压缩自己的上下文，报小了会压得晚。
    """
    from app.api.openai_routes import ChatRequest, _request_input_floor

    long_text = "The quick brown fox jumps over the lazy dog. " * 400
    content = sse(
        ("output", {"response": "ok"}),
        (
            "token_usage",
            {"prompt_tokens": 50, "completion_tokens": 5, "cache_read_tokens": 40},
        ),
        ("done", {"finish_reason": "stop"}),
    )
    seen: list[dict] = []
    app, client = make_client(config, content, seen)
    with client:
        prepare(app, client)
        payload = {
            "model": "ide-test-model",
            "messages": [{"role": "user", "content": long_text}],
        }
        floor = _request_input_floor(ChatRequest(**payload))
        assert floor > 1000

        response = client.post(
            "/v1/chat/completions", headers=auth(config), json=payload
        )
        assert response.status_code == 200, response.text
        usage = response.json()["usage"]
        assert usage["prompt_tokens"] == floor
        assert usage["total_tokens"] == floor + 5
        assert usage["prompt_tokens_details"]["cached_tokens"] == 40
        # 记账仍用上游报的数字：积分分摊和裁剪预算都以它为准
        events = app.state.api_keys.events()
        assert events and events[0]["prompt_tokens"] == 50

        stream_response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json=dict(payload, stream=True),
        )
        assert stream_response.status_code == 200, stream_response.text
        frames = [
            json.loads(line[5:])
            for line in stream_response.text.splitlines()
            if line.startswith("data:") and line[5:].strip() != "[DONE]"
        ]
        final = [frame["usage"] for frame in frames if frame.get("usage")]
        assert final and final[-1]["prompt_tokens"] == floor

    # 上游报的数不小时保持原样，不会被抬高
    big = sse(
        ("output", {"response": "ok"}),
        ("token_usage", {"prompt_tokens": floor + 500, "completion_tokens": 1}),
        ("done", {"finish_reason": "stop"}),
    )
    app2, client2 = make_client(config, big, [])
    with client2:
        prepare(app2, client2)
        same = client2.post(
            "/v1/chat/completions", headers=auth(config), json=payload
        )
        assert same.status_code == 200, same.text
        assert same.json()["usage"]["prompt_tokens"] == floor + 500


def test_usage_lookup_by_request_id(config) -> None:
    content = sse(
        ("output", {"response": "ok"}),
        (
            "token_usage",
            {
                "prompt_tokens": 100,
                "completion_tokens": 5,
                "cache_read_tokens": 40,
            },
        ),
        ("done", {"finish_reason": "stop"}),
    )
    seen: list[dict] = []
    app, client = make_client(config, content, seen)
    with client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code == 200, response.text
        request_id = response.headers["X-Request-Id"]

        usage = client.get(f"/v1/usage/{request_id}", headers=auth(config))
        assert usage.status_code == 200, usage.text
        body = usage.json()
        assert body["request_id"] == request_id
        assert body["model"] == "ide-test-model"
        assert body["prompt_tokens"] == 100
        assert body["completion_tokens"] == 5
        assert body["cached_tokens"] == 40
        # 这里没有账单回查，billing_ok 应为 false，调用方据此重试
        assert body["billing_ok"] is False

        missing = client.get("/v1/usage/req_missing", headers=auth(config))
        assert missing.status_code == 404
        assert client.get(f"/v1/usage/{request_id}").status_code == 401


def test_chat_tool_calls_and_max_variant(config) -> None:
    block = (
        "<trae_mouth_tool_call>"
        '{"name":"get_weather","arguments":{"city":"Beijing"}}'
        "</trae_mouth_tool_call>"
    )
    content = sse(
        ("output", {"response": block[:20]}),
        ("output", {"response": block[20:]}),
        ("done", {"finish_reason": "stop"}),
    )
    seen: list[dict] = []
    app, client = make_client(config, content, seen)
    with client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "trae_max_mode": True,
                "messages": [{"role": "user", "content": "weather?"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "get_weather",
                            "description": "Weather",
                            "parameters": {
                                "type": "object",
                                "properties": {"city": {"type": "string"}},
                                "required": ["city"],
                            },
                        },
                    }
                ],
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        message = body["choices"][0]["message"]
        assert message["content"] is None
        assert message["tool_calls"][0]["function"]["name"] == "get_weather"
        assert (
            json.loads(message["tool_calls"][0]["function"]["arguments"])["city"]
            == "Beijing"
        )
        assert body["choices"][0]["finish_reason"] == "tool_calls"
        assert seen and seen[0]["model_name"] == "test-model__max"


def test_chat_requires_api_key(config) -> None:
    content = sse(("done", {}))
    app, client = make_client(config, content, [])
    with client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer wrong"},
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code == 401


def test_chat_session_id_is_stable_per_conversation(config) -> None:
    content = sse(
        ("output", {"response": "ok"}),
        ("done", {"finish_reason": "stop"}),
    )
    seen: list[dict] = []
    app, client = make_client(config, content, seen)
    with client:
        prepare(app, client)
        first = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "first question"}],
            },
        )
        second = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [
                    {"role": "user", "content": "first question"},
                    {"role": "assistant", "content": "ok"},
                    {"role": "user", "content": "follow up"},
                ],
            },
        )
        other = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "different conversation"}],
            },
        )
        assert first.status_code == second.status_code == other.status_code == 200
        first_session = first.json()["trae"]["session_id"]
        second_session = second.json()["trae"]["session_id"]
        other_session = other.json()["trae"]["session_id"]
        # 对外暴露的会话 id 按对话稳定，客户端据此做粘性
        assert first_session == second_session
        assert other_session != first_session
        # 发给上游的会话 id 每次请求都不同：账单按会话结算，
        # 共用一个 id 只能拿到累计值，算不出单次成本
        assert seen[0]["conversation_id"] != seen[1]["conversation_id"]
        assert seen[2]["conversation_id"] != seen[0]["conversation_id"]
        assert seen[0]["conversation_id"] and seen[1]["conversation_id"]

        explicit = "11111111-1111-4111-8111-111111111111"
        explicit_response = client.post(
            "/v1/chat/completions",
            headers={**auth(config), "X-Conversation-Id": explicit},
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "client supplied id"}],
            },
        )
        assert explicit_response.status_code == 200
        assert explicit_response.json()["trae"]["session_id"] == explicit
        assert seen[3]["conversation_id"] != explicit


def test_chat_truncated_tool_call_reports_error(config) -> None:
    content = sse(
        (
            "output",
            {
                "response": (
                    '<trae_mouth_tool_call>{"name":"get_weather",'
                    '"arguments":{"city":"Bei'
                )
            },
        ),
        ("done", {"finish_reason": "stop"}),
    )
    app, client = make_client(config, content, [])
    tool = {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Weather",
            "parameters": {"type": "object"},
        },
    }
    with client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "weather?"}],
                "tools": [tool],
            },
        )
        assert response.status_code == 502
        assert "truncated" in response.text or "interrupted" in response.text


def test_chat_missing_done_reports_error(config) -> None:
    content = sse(("output", {"response": "partial"}))
    app, client = make_client(config, content, [])
    with client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code == 502
        assert "done" in response.text


def test_chat_queue_continue_reports_retryable_error(config) -> None:
    content = sse(("queue_continue", {}))
    app, client = make_client(config, content, [])
    with client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code == 503
        assert "retry" in response.text


def test_chat_queue_wait_announces_on_stream(config) -> None:
    """排队等首字时先发一条提示，不要对着空白连接干等。"""

    content = sse(
        ("request_wait_in_queue", {}),
        ("text_delta", {"delta": "hi"}),
        ("done", {"finish_reason": "stop"}),
    )
    app, client = make_client(config, content, [])
    with client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
        )
        assert response.status_code == 200
        assert "上游模型繁忙" in response.text
        assert "hi" in response.text


def test_queue_notice_stream_prepends_only_once() -> None:
    """连续多条排队通知只提示一次，后面的事件原样透传。"""

    import asyncio

    from app.api import openai_routes

    async def events():
        yield {"event": "request_wait_in_queue", "data": {}}
        yield {"event": "request_wait_in_queue", "data": {}}
        yield {"event": "text_delta", "data": {"delta": "hi"}}

    async def collect():
        return [event async for event in openai_routes._queue_notice_stream(events())]

    out = asyncio.run(collect())
    assert out[0]["event"] == "reasoning_delta"
    assert "上游模型繁忙" in out[0]["data"]["delta"]
    assert [item["event"] for item in out[1:]] == [
        "request_wait_in_queue",
        "request_wait_in_queue",
        "text_delta",
    ]


def test_chat_content_security_maps_to_filter(config) -> None:
    content = sse(
        ("content_security", {"message": "blocked"}),
        ("done", {"finish_reason": "stop"}),
    )
    app, client = make_client(config, content, [])
    with client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code == 200
        assert response.json()["choices"][0]["finish_reason"] == "content_filter"


def test_chat_account_header_selects_requested_account(config) -> None:
    content = sse(
        ("output", {"response": "ok"}),
        ("done", {"finish_reason": "stop"}),
    )
    app, client = make_client(config, content, [])
    with client:
        first_id = prepare(app, client)
        store = app.state.accounts
        token = make_jwt({"data": {"id": "user-2"}, "exp": 4102444800})
        second, _ = store.add_manual(
            token=token,
            user_id="user-2",
            refresh_token="refresh-2",
            token_expires_at=int(time.time()) + 86400,
            device=build_device(),
        )
        response = client.post(
            "/v1/chat/completions",
            headers={**auth(config), "X-Account-Id": second.id},
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["trae"]["account_id"] == second.id


def test_chat_requested_account_never_fails_over(config) -> None:
    """指定账号是定点测试：这个号出错就按它的结果报错，不换别的号。"""

    content = sse(
        ("output", {"response": "from account 1"}),
        ("done", {"finish_reason": "stop"}),
    )
    seen: list[dict] = []
    app, client = make_client(config, content, seen)
    with client:
        first = prepare(app, client)
        store = app.state.accounts
        token = make_jwt({"data": {"id": "user-2"}, "exp": 4102444800})
        second, _ = store.add_manual(
            token=token,
            user_id="user-2",
            refresh_token="refresh-2",
            token_expires_at=int(time.time()) + 86400,
            device=build_device(),
        )
        # 指定的号正在冷却：也不能悄悄换到健康的号上
        store.set_status(
            second.id, "cooldown", "HTTP 502 test", cooldown_until=int(time.time()) + 300
        )
        response = client.post(
            "/v1/chat/completions",
            headers={**auth(config), "X-Account-Id": second.id},
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code == 503, response.text
        # 一次上游请求都没发：健康的号没有被轮询到
        assert seen == []
        assert store.get(second.id).status == "cooldown"


def test_chat_requested_account_error_is_not_retried_on_other_account(config) -> None:
    """指定账号报可换号的错误（502）时只试这一个号一次。"""

    content = sse(
        ("error", {"code": 500, "message": "boom"}),
        ("done", {"finish_reason": "stop"}),
    )
    seen: list[dict] = []
    app, client = make_client(config, content, seen)
    with client:
        first = prepare(app, client)
        store = app.state.accounts
        token = make_jwt({"data": {"id": "user-2"}, "exp": 4102444800})
        second, _ = store.add_manual(
            token=token,
            user_id="user-2",
            refresh_token="refresh-2",
            token_expires_at=int(time.time()) + 86400,
            device=build_device(),
        )
        response = client.post(
            "/v1/chat/completions",
            headers={**auth(config), "X-Account-Id": second.id},
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code >= 400
        # 只打了指定账号一次，健康账号没有被轮询到
        assert len(seen) == 1
        assert first != second.id
        assert store.get(first).status == "active"


def test_chat_without_tools_keeps_tool_markup_as_content(config) -> None:
    raw = '<tool_call>{"name":"get_weather","arguments":{}}</tool_call>'
    content = sse(
        ("output", {"response": raw}),
        ("done", {"finish_reason": "stop"}),
    )
    app, client = make_client(config, content, [])
    with client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "show an example"}],
            },
        )
        assert response.status_code == 200
        message = response.json()["choices"][0]["message"]
        assert message["content"] == raw
        assert not message.get("tool_calls")


def test_translator_streams_thinking_phase_and_thought_event() -> None:
    translator = OpenAIStreamTranslator("test-model")
    chunks: list[str] = []
    for event in (
        {"event": "output", "data": {"response": "plan", "phase": "thinking"}},
        {"event": "thought", "data": {"thought": " more"}},
        {"event": "output", "data": {"response": "answer", "phase": "answer"}},
        {"event": "done", "data": {"finish_reason": "stop"}},
    ):
        chunks.extend(translator.feed(event))
    chunks.extend(translator.finalize())
    reasoning = ""
    content = ""
    for chunk in chunks:
        if not chunk.startswith("data: {"):
            continue
        payload = json.loads(chunk[6:].strip())
        for choice in payload.get("choices") or []:
            delta = choice.get("delta") or {}
            if isinstance(delta.get("reasoning_content"), str):
                reasoning += delta["reasoning_content"]
            if isinstance(delta.get("content"), str):
                content += delta["content"]
    assert reasoning == "plan more"
    assert content == "answer"


def test_translator_result_carries_fingerprint_and_logprobs() -> None:
    translator = OpenAIStreamTranslator("test-model")
    translator.feed({"event": "output", "data": {"response": "hi"}})
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    result = translator.result()
    fingerprint = result["system_fingerprint"]
    assert isinstance(fingerprint, str) and len(fingerprint) == 16
    assert result["choices"][0]["logprobs"] is None

    payloads = [
        json.loads(chunk[6:].strip())
        for chunk in translator.finalize()
        if chunk.startswith("data: {")
    ]
    assert payloads
    assert all(item["system_fingerprint"] == fingerprint for item in payloads)
    assert all(item["choices"][0]["logprobs"] is None for item in payloads)


def test_translator_mirrors_reasoning_when_answer_is_empty() -> None:
    translator = OpenAIStreamTranslator("test-model", reasoning_as_content=True)
    chunks: list[str] = []
    chunks.extend(
        translator.feed(
            {"event": "output", "data": {"reasoning_content": "only reasoning"}}
        )
    )
    chunks.extend(translator.feed({"event": "done", "data": {"finish_reason": "stop"}}))
    chunks.extend(translator.finalize())
    content = ""
    for chunk in chunks:
        if not chunk.startswith("data: {"):
            continue
        payload = json.loads(chunk[6:].strip())
        for choice in payload.get("choices") or []:
            delta = choice.get("delta") or {}
            if isinstance(delta.get("content"), str):
                content += delta["content"]
    assert content == "only reasoning"
    message = translator.message()
    assert message["content"] == "only reasoning"
    assert message["reasoning_content"] == "only reasoning"


def test_translator_raises_when_tools_expected_but_only_reasoning() -> None:
    translator = OpenAIStreamTranslator(
        "test-model", tools_expected=True, reasoning_as_content=True
    )
    translator.feed(
        {"event": "output", "data": {"reasoning_content": "I will run a check"}}
    )
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    # 带工具却只出思考：不再把思考镜像成正文（客户端会把它当最终答案，
    # 长上下文里还可能被输出额度截断），改为报错让上游重试或换号。
    with pytest.raises(UpstreamError) as excinfo:
        translator.finalize()
    assert "reasoning" in str(excinfo.value)
    assert excinfo.value.account_fault is False


def test_translator_does_not_mirror_reasoning_when_answer_exists() -> None:
    translator = OpenAIStreamTranslator("test-model", reasoning_as_content=True)
    translator.feed(
        {"event": "output", "data": {"reasoning_content": "think", "response": "answer"}}
    )
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    translator.finalize()
    assert translator.message()["content"] == "answer"


def test_reasoning_effort_downgrades_to_supported_level(config) -> None:
    content = sse(
        ("output", {"response": "ok"}),
        ("done", {"finish_reason": "stop"}),
    )
    seen: list[dict] = []
    app, client = make_client(config, content, seen)
    with client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "reasoning_effort": "extra_high",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code == 200, response.text
        assert seen[0]["reasoning_effort"] == "high"
        assert response.json()["trae"]["reasoning_effort_applied"] == "high"


def test_translator_repairs_tool_arguments() -> None:
    schema = {
        "type": "object",
        "properties": {"x": {"type": "integer"}},
        "required": ["x"],
    }
    translator = OpenAIStreamTranslator(
        "test-model",
        tools_expected=True,
        tool_schemas={"get": schema},
    )
    block = (
        "<trae_mouth_tool_call>"
        '{"name":"get","arguments":{"x":"7"}}'
        "</trae_mouth_tool_call>"
    )
    translator.feed({"event": "output", "data": {"response": block}})
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    translator.finalize()
    call = translator.message()["tool_calls"][0]
    assert json.loads(call["function"]["arguments"]) == {"x": 7}


def test_missing_tool_arguments_are_passed_through() -> None:
    """缺必填字段不再中断整轮请求，调用原样下发由客户端报错。"""
    schema = {
        "type": "object",
        "properties": {"file_path": {"type": "string"}},
        "required": ["file_path"],
    }
    translator = OpenAIStreamTranslator(
        "test-model",
        tools_expected=True,
        tool_schemas={"Read": schema},
        strict_tool_args=True,
    )
    block = (
        "<trae_mouth_tool_call>"
        '{"name":"Read","arguments":{"path":"a.py"}}'
        "</trae_mouth_tool_call>"
    )
    translator.feed({"event": "output", "data": {"response": block}})
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    translator.finalize()
    calls = translator.message()["tool_calls"]
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "Read"
    assert json.loads(calls[0]["function"]["arguments"]) == {"path": "a.py"}


def test_unparseable_tool_arguments_drop_call_without_400() -> None:
    """参数连 JSON 都解析不出来时丢弃该调用，不再把整轮请求打成 400。"""
    schema = {
        "type": "object",
        "properties": {"file_path": {"type": "string"}},
        "required": ["file_path"],
    }
    translator = OpenAIStreamTranslator(
        "test-model",
        tools_expected=True,
        tool_schemas={"Read": schema},
        strict_tool_args=True,
    )
    assert (
        translator.feed(
            {
                "event": "output",
                "data": {
                    "tool_calls": [{"name": "Read", "arguments": "{not json"}],
                },
            }
        )
        == []
    )
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    with pytest.raises(UpstreamError) as info:
        translator.finalize()
    assert info.value.status_code != 400
    assert info.value.account_fault is False
    assert "invalid arguments" in str(info.value)


def test_translator_requires_tool_call_when_requested() -> None:
    translator = OpenAIStreamTranslator(
        "test-model",
        tools_expected=True,
        tools_required=True,
    )
    translator.feed({"event": "output", "data": {"response": "plain answer"}})
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    with pytest.raises(UpstreamError):
        translator.finalize()


def test_translator_emits_tool_call_before_finalize() -> None:
    translator = OpenAIStreamTranslator("test-model", tools_expected=True)
    block = (
        "<trae_mouth_tool_call>"
        '{"name":"get","arguments":{"x":1}}'
        "</trae_mouth_tool_call>"
    )
    first = translator.feed({"event": "output", "data": {"response": block}})
    assert any('"tool_calls": [{' in chunk for chunk in first)
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    final = translator.finalize()
    assert not any('"tool_calls": [{' in chunk for chunk in final)


def test_stream_multiple_tool_calls_in_one_turn() -> None:
    """一轮两个调用、且标记被拆到多个事件里，都要按两个 index 发出去。"""
    translator = OpenAIStreamTranslator("test-model", tools_expected=True)
    translator.feed(
        {
            "event": "output",
            "data": {"response": "<tool_call><function=read_file><parameter=path>a.t"},
        }
    )
    translator.feed(
        {
            "event": "output",
            "data": {
                "response": (
                    "xt</parameter></function>"
                    "<function=read_file><parameter=path>b.txt</parameter></function>"
                )
            },
        }
    )
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    chunks = translator.finalize()
    emitted = []
    for chunk in chunks:
        text = chunk[len("data: ") :].strip() if chunk.startswith("data: ") else chunk
        try:
            delta = json.loads(text)["choices"][0]["delta"]
        except (ValueError, KeyError, IndexError):
            continue
        emitted.extend(delta.get("tool_calls") or [])
    calls = translator.message()["tool_calls"]
    assert [call["function"]["name"] for call in calls] == ["read_file", "read_file"]
    assert [json.loads(call["function"]["arguments"]) for call in calls] == [
        {"path": "a.txt"},
        {"path": "b.txt"},
    ]
    assert len({call["id"] for call in calls}) == 2
    assert len(emitted) == 2
    assert sorted(item["index"] for item in emitted) == [0, 1]


def test_stream_unparseable_call_attempt_does_not_leak_markup() -> None:
    """写到一半的调用标记不能当正文漏给用户。"""
    translator = OpenAIStreamTranslator("test-model", tools_expected=True)
    translator.feed(
        {
            "event": "output",
            "data": {
                "response": (
                    "<tool_call><function=read_file><parameter=path>a.txt"
                    "</parameter><parameter=content>hel"
                )
            },
        }
    )
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    with pytest.raises(UpstreamError):
        translator.finalize()


def test_stream_truncated_call_keeps_prose_only() -> None:
    """有正文时只丢标记，正文照常输出。"""
    translator = OpenAIStreamTranslator("test-model", tools_expected=True)
    chunks = translator.feed(
        {
            "event": "output",
            "data": {
                "response": (
                    "好的，我来读。\n"
                    "<tool_call><function=read_file><parameter=path>a.txt"
                    "</parameter><parameter=content>hel"
                )
            },
        }
    )
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    chunks.extend(translator.finalize())
    body = "".join(chunks)
    assert "好的，我来读。" in body
    assert "<tool_call" not in body
    assert "<parameter" not in body
    assert not translator.message().get("tool_calls")


def test_undeclared_tool_names_are_dropped() -> None:
    """模型编造的工具名不能下发给客户端。"""
    schema = {"type": "object", "properties": {"path": {"type": "string"}}}
    translator = OpenAIStreamTranslator(
        "test-model", tools_expected=True, tool_schemas={"read_file": schema}
    )
    translator.feed(
        {
            "event": "output",
            "data": {"response": '<tool_call>{"name":"tool_name","arguments":{}}</tool_call>'},
        }
    )
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    with pytest.raises(UpstreamError) as info:
        translator.finalize()
    assert "neither text nor a tool call" in str(info.value)


def test_parallel_wrapper_expands_to_declared_calls() -> None:
    """multi_tool_use.parallel 拆成真实调用。"""
    schema = {"type": "object", "properties": {"path": {"type": "string"}}}
    translator = OpenAIStreamTranslator(
        "test-model", tools_expected=True, tool_schemas={"read_file": schema}
    )
    wrapper = {
        "name": "multi_tool_use.parallel",
        "arguments": {
            "tool_uses": [
                {
                    "recipient_name": "functions.read_file",
                    "parameters": {"path": "a.txt"},
                },
                {
                    "recipient_name": "functions.read_file",
                    "parameters": {"path": "b.txt"},
                },
            ]
        },
    }
    translator.feed(
        {
            "event": "output",
            "data": {"response": "<tool_call>" + json.dumps(wrapper) + "</tool_call>"},
        }
    )
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    translator.finalize()
    calls = translator.message()["tool_calls"]
    assert [call["function"]["name"] for call in calls] == ["read_file", "read_file"]
    assert [json.loads(call["function"]["arguments"]) for call in calls] == [
        {"path": "a.txt"},
        {"path": "b.txt"},
    ]


def test_chat_failover_and_affinity(config) -> None:
    config.api_key = "test-key"
    content = sse(
        ("output", {"response": "ok"}),
        ("done", {"finish_reason": "stop"}),
    )
    seen_tokens: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/llm_raw_chat"):
            seen_tokens.append(request.headers.get("authorization", ""))
            if len(seen_tokens) == 1:
                return httpx.Response(429, text="rate limited")
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=content,
            )
        return httpx.Response(500, text="unexpected")

    app = create_app(config, transport=httpx.MockTransport(handler))
    client = TestClient(app)
    with client:
        first_id = prepare(app, client)
        store = app.state.accounts
        token = make_jwt({"data": {"id": "user-2"}, "exp": 4102444800})
        second, _ = store.add_manual(
            token=token,
            user_id="user-2",
            refresh_token="refresh-2",
            token_expires_at=int(time.time()) + 86400,
            device=build_device(),
        )
        payload = {
            "model": "ide-test-model",
            "messages": [{"role": "user", "content": "same conversation"}],
        }
        first_response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json=payload,
        )
        assert first_response.status_code == 200, first_response.text
        body = first_response.json()
        assert body["trae"]["account_id"] == second.id
        assert body["trae"]["failover"] is True
        assert store.get(first_id).status == "cooldown"

        second_response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json=payload,
        )
        assert second_response.status_code == 200, second_response.text
        assert second_response.json()["trae"]["account_id"] == second.id
        assert len(seen_tokens) == 3
        assert seen_tokens[1] == seen_tokens[2]


def test_preflight_treats_empty_completion_as_empty() -> None:
    async def events():
        yield {"event": "metadata", "data": {}}
        yield {"event": "output", "data": {"phase": "thinking"}}
        yield {"event": "done", "data": {}}

    buffered, ok = asyncio.run(_preflight_stream(events(), 5))
    assert ok is False
    assert buffered


def test_preflight_returns_on_first_payload() -> None:
    async def events():
        yield {"event": "metadata", "data": {}}
        yield {"event": "output", "data": {"response": "hi"}}
        yield {"event": "done", "data": {}}

    buffered, ok = asyncio.run(_preflight_stream(events(), 5))
    assert ok is True
    assert buffered[-1]["data"]["response"] == "hi"


def test_preflight_keeps_waiting_while_queued() -> None:
    """排队超过单次等待上限也继续等：换号解决不了上游繁忙。"""

    async def events():
        yield {"event": "request_wait_in_queue", "data": {}}
        await asyncio.sleep(0.15)
        yield {"event": "output", "data": {"response": "hi"}}

    # 单次等待上限 0.05s，比排队间隔短；旧逻辑会在这里抛 503
    buffered, ok = asyncio.run(_preflight_stream(events(), 0.05))
    assert ok is True
    assert buffered[-1]["data"]["response"] == "hi"
def test_upstream_param_error_is_request_level() -> None:
    assert (
        _upstream_error_status(
            {"code": 4001, "message": "We're sorry, the param is invalid."}
        )
        == 400
    )
    assert _upstream_error_status({"code": 9999, "message": "upstream down"}) == 502


def test_chat_stops_after_repeated_upstream_error(config) -> None:
    config.api_key = "test-key"
    config.account_failover_limit = 5
    repeated = sse(("error", {"code": 9999, "message": "same failure"}))
    seen_tokens: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/llm_raw_chat"):
            seen_tokens.append(request.headers.get("authorization", ""))
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=repeated,
            )
        return httpx.Response(500, text="unexpected")

    app = create_app(config, transport=httpx.MockTransport(handler))
    client = TestClient(app)
    with client:
        first_id = prepare(app, client)
        store = app.state.accounts
        extra_ids: list[str] = []
        for index in (2, 3):
            token = make_jwt({"data": {"id": f"user-{index}"}, "exp": 4102444800})
            record, _ = store.add_manual(
                token=token,
                user_id=f"user-{index}",
                refresh_token=f"refresh-{index}",
                token_expires_at=int(time.time()) + 86400,
                device=build_device(),
            )
            extra_ids.append(record.id)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "same error"}],
            },
        )
        assert response.status_code == 502
        assert "same failure" in response.text
        assert len(seen_tokens) == 2
        assert store.get(first_id).status == "cooldown"
        assert store.get(extra_ids[0]).status == "active"
        assert store.get(extra_ids[1]).status == "active"


def test_chat_empty_response_retries_without_cooldown(config) -> None:
    config.api_key = "test-key"
    empty = sse(("metadata", {}), ("done", {}))
    good = sse(("output", {"response": "ok"}), ("done", {"finish_reason": "stop"}))
    seen_tokens: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/llm_raw_chat"):
            seen_tokens.append(request.headers.get("authorization", ""))
            content = empty if len(seen_tokens) == 1 else good
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=content,
            )
        return httpx.Response(500, text="unexpected")

    app = create_app(config, transport=httpx.MockTransport(handler))
    client = TestClient(app)
    with client:
        first_id = prepare(app, client)
        store = app.state.accounts
        token = make_jwt({"data": {"id": "user-2"}, "exp": 4102444800})
        second, _ = store.add_manual(
            token=token,
            user_id="user-2",
            refresh_token="refresh-2",
            token_expires_at=int(time.time()) + 86400,
            device=build_device(),
        )
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "empty then ok"}],
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["choices"][0]["message"]["content"] == "ok"
        assert response.json()["trae"]["account_id"] == second.id
        assert store.get(first_id).status == "active"
        assert len(seen_tokens) == 2


def collect_deltas(chunks: list[str]) -> tuple[str, list[tuple[str, dict]]]:
    content = ""
    calls: list[tuple[str, dict]] = []
    for chunk in chunks:
        if not chunk.startswith("data: {"):
            continue
        for choice in json.loads(chunk[6:].strip())["choices"]:
            delta = choice.get("delta") or {}
            content += delta.get("content") or ""
            for call in delta.get("tool_calls") or []:
                calls.append(
                    (call["function"]["name"], json.loads(call["function"]["arguments"]))
                )
    return content, calls


def translate(pieces: list[str], **options) -> tuple[str, list[tuple[str, dict]]]:
    translator = OpenAIStreamTranslator("test-model", **options)
    chunks: list[str] = []
    for piece in pieces:
        chunks.extend(translator.feed({"event": "output", "data": {"response": piece}}))
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    chunks.extend(translator.finalize())
    return collect_deltas(chunks)


def test_translator_delivers_call_whose_argument_quotes_dsml() -> None:
    sample = (
        '<||DSML||invoke name="Read">'
        '<||DSML||parameter name="file_path" string="true">a.py'
        "</||DSML||parameter></||DSML||invoke>"
    )
    block = (
        "我来改。\n< | | DSML | | tool_calls>\n"
        '< | | DSML | | invoke name="Edit">\n'
        "< | | DSML | | parameter name=\"file_path\" string=\"true\">"
        "tests/x.py</ | | DSML | | parameter>\n"
        "< | | DSML | | parameter name=\"old_string\" string=\"true\">"
        f"old = '{sample}'\n"
        "</ | | DSML | | parameter>\n"
        "< | | DSML | | parameter name=\"new_string\" string=\"true\">"
        "new</ | | DSML | | parameter>\n"
        "</ | | DSML | | invoke>\n</ | | DSML | | invoke>"
    )
    content, calls = translate(
        [block[:60], block[60:140], block[140:]],
        tools_expected=True,
        tool_schemas={
            "Edit": {
                "type": "object",
                "properties": {
                    name: {"type": "string"}
                    for name in ("file_path", "old_string", "new_string")
                },
                "required": ["file_path", "old_string", "new_string"],
            }
        },
        strict_tool_args=True,
    )
    assert content == "我来改。\n"
    assert calls == [
        (
            "Edit",
            {
                "file_path": "tests/x.py",
                "old_string": f"old = '{sample}'\n",
                "new_string": "new",
            },
        )
    ]


def test_translator_does_not_leak_held_marker_at_finalize() -> None:
    content, calls = translate(
        [
            "我把工具调用链路重新过一遍。\n\n",
            "< | | DS",
            "ML | | tool_",
            'calls>\n< | | DSML | | invoke name="Bash">',
            "< | | DSML | | parameter name=\"command\" string=\"true\">"
            "echo hi</ | | DSML | | parameter>",
            "\n</ | | DSML | | invoke>",
        ],
        tools_expected=True,
    )
    assert content == "我把工具调用链路重新过一遍。\n\n"
    assert calls == [("Bash", {"command": "echo hi"})]


def test_translator_does_not_leak_fullwidth_marker_split_across_chunks() -> None:
    # 线上真实分块：全角竖线的前半截单独一块，" calls>" 在下一块
    content, calls = translate(
        [
            "我来看一下 <｜｜DSML｜｜",
            " calls>\n"
            '<｜｜DSML｜｜ invoke name="Bash">'
            '<｜｜DSML｜｜ parameter name="command" string="true">'
            "dir C:\\work\\project"
            "</｜｜DSML｜｜ parameter>\n</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>",
        ],
        tools_expected=True,
    )
    assert content == "我来看一下 "
    assert calls == [("Bash", {"command": r"dir C:\work\project"})]


def test_translator_does_not_leak_fullwidth_marker_without_prose() -> None:
    # 没有任何正文时，客户端不应收到记号文本
    content, calls = translate(
        [
            "<｜｜DSML｜｜",
            " calls>\n"
            '<｜｜DSML｜｜ invoke name="Read">'
            '<｜｜DSML｜｜ parameter name="file_path" string="true">a.py'
            "</｜｜DSML｜｜ parameter>\n</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>",
        ],
        tools_expected=True,
    )
    assert content == ""
    assert calls == [("Read", {"file_path": "a.py"})]


def test_translator_keeps_quoted_call_marker_as_text() -> None:
    content, calls = translate(
        ["格式是 <tool_call> 这样写\n", "结束"], tools_expected=True
    )
    assert content == "格式是 <tool_call> 这样写\n结束"
    assert calls == []


def test_translator_truncated_native_call_is_not_account_fault() -> None:
    translator = OpenAIStreamTranslator("test-model", tools_expected=True)
    translator.feed(
        {
            "event": "output",
            "data": {
                "response": (
                    "<||DSML||tool_calls>"
                    '<||DSML||invoke name="Edit">'
                    '<||DSML||parameter name="new_string" string="true">half'
                )
            },
        }
    )
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    with pytest.raises(UpstreamError) as info:
        translator.finalize()
    assert "truncated" in str(info.value)
    assert info.value.account_fault is False


def test_model_output_errors_are_not_account_faults() -> None:
    required = OpenAIStreamTranslator(
        "test-model", tools_expected=True, tools_required=True
    )
    required.feed({"event": "output", "data": {"response": "plain answer"}})
    required.feed({"event": "done", "data": {"finish_reason": "stop"}})
    with pytest.raises(UpstreamError) as info:
        required.finalize()
    assert info.value.account_fault is False

    empty = OpenAIStreamTranslator("test-model", tools_expected=True)
    empty.feed({"event": "done", "data": {"finish_reason": "stop"}})
    with pytest.raises(UpstreamError) as info:
        empty.finalize()
    assert info.value.account_fault is False

    schema = {
        "type": "object",
        "properties": {"file_path": {"type": "string"}},
        "required": ["file_path"],
    }
    invalid = OpenAIStreamTranslator(
        "test-model",
        tools_expected=True,
        tool_schemas={"Read": schema},
        strict_tool_args=True,
    )
    # 参数解析失败的调用只丢弃，不再把整轮升级成 400
    assert (
        invalid.feed(
            {
                "event": "output",
                "data": {
                    "tool_calls": [{"name": "Read", "arguments": "{not json"}],
                },
            }
        )
        == []
    )
    invalid.feed({"event": "done", "data": {"finish_reason": "stop"}})
    with pytest.raises(UpstreamError) as info:
        invalid.finalize()
    assert info.value.status_code != 400
    assert info.value.account_fault is False
    assert "invalid arguments" in str(info.value)


def test_upstream_error_with_embedded_status_is_classified() -> None:
    assert (
        _upstream_error_status(
            {
                "message": (
                    'model service is unavailable Error code: 400 - '
                    '{"code":"InvalidParameter"}'
                )
            }
        )
        == 400
    )
    assert _upstream_error_status({"message": "Error code: 404 - no model"}) == 400
    assert _upstream_error_status({"message": "Error code: 429 - busy"}) == 429
    assert _upstream_error_status({"message": "Error code: 401 - expired"}) == 401
    assert _upstream_error_status({"message": "Error code: 500 - down"}) == 502


def test_chat_bad_model_output_retries_without_cooldown(config) -> None:
    config.api_key = "test-key"
    truncated = sse(
        (
            "output",
            {
                "response": (
                    "<||DSML||tool_calls>"
                    '<||DSML||invoke name="Edit">'
                    '<||DSML||parameter name="new_string" string="true">half'
                )
            },
        ),
        ("done", {"finish_reason": "stop"}),
    )
    good = sse(("output", {"response": "ok"}), ("done", {"finish_reason": "stop"}))
    seen_tokens: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/llm_raw_chat"):
            seen_tokens.append(request.headers.get("authorization", ""))
            content = truncated if len(seen_tokens) == 1 else good
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=content,
            )
        return httpx.Response(500, text="unexpected")

    app = create_app(config, transport=httpx.MockTransport(handler))
    client = TestClient(app)
    with client:
        first_id = prepare(app, client)
        store = app.state.accounts
        token = make_jwt({"data": {"id": "user-2"}, "exp": 4102444800})
        second, _ = store.add_manual(
            token=token,
            user_id="user-2",
            refresh_token="refresh-2",
            token_expires_at=int(time.time()) + 86400,
            device=build_device(),
        )
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "edit it"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "Edit",
                            "parameters": {
                                "type": "object",
                                "properties": {"new_string": {"type": "string"}},
                                "required": ["new_string"],
                            },
                        },
                    }
                ],
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["choices"][0]["message"]["content"] == "ok"
        assert response.json()["trae"]["account_id"] == second.id
        assert store.get(first_id).status == "active"
        assert len(seen_tokens) == 2


def test_chat_stream_invalid_arguments_keep_account_active(config) -> None:
    content = sse(
        (
            "output",
            {"tool_calls": [{"name": "Read", "arguments": "{not json"}]},
        ),
        ("done", {"finish_reason": "stop"}),
    )
    app, client = make_client(config, content, [])
    tool = {
        "type": "function",
        "function": {
            "name": "Read",
            "parameters": {
                "type": "object",
                "properties": {"file_path": {"type": "string"}},
                "required": ["file_path"],
            },
        },
    }
    with client:
        first_id = prepare(app, client)
        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "stream": True,
                "messages": [{"role": "user", "content": "read it"}],
                "tools": [tool],
            },
        ) as response:
            assert response.status_code == 200
            body = "".join(response.iter_text())
        assert '"error"' in body
        # 参数写坏的调用被丢弃后这一轮没有可用产出，按模型输出错误收尾，
        # 不再返回 400，也不会冷却账号
        assert "invalid arguments" in body
        assert "data: [DONE]" in body
        assert app.state.accounts.get(first_id).status == "active"


def test_chat_stream_error_closes_with_finish_reason(config) -> None:
    content = sse(
        (
            "output",
            {
                "response": (
                    '<trae_mouth_tool_call>{"name":"get_weather",'
                    '"arguments":{"city":"Bei'
                )
            },
        ),
        ("done", {"finish_reason": "stop"}),
    )
    app, client = make_client(config, content, [])
    tool = {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Weather",
            "parameters": {"type": "object"},
        },
    }
    with client:
        prepare(app, client)
        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "stream": True,
                "messages": [{"role": "user", "content": "weather?"}],
                "tools": [tool],
            },
        ) as response:
            assert response.status_code == 200
            body = "".join(response.iter_text())
    assert '"error"' in body
    assert body.rstrip().endswith("data: [DONE]")
    reasons = [
        choice.get("finish_reason")
        for line in body.splitlines()
        if line.startswith("data: {")
        for choice in json.loads(line[6:]).get("choices") or []
    ]
    # 错误之后仍有终态块：只认 finish_reason 的客户端不会停在「思考中」
    assert "stop" in reasons


def test_chat_request_level_upstream_error_does_not_cool_accounts(config) -> None:
    config.api_key = "test-key"
    bad = sse(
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
    seen_tokens: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/llm_raw_chat"):
            seen_tokens.append(request.headers.get("authorization", ""))
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=bad,
            )
        return httpx.Response(500, text="unexpected")

    app = create_app(config, transport=httpx.MockTransport(handler))
    client = TestClient(app)
    with client:
        account_ids = [prepare(app, client)]
        store = app.state.accounts
        for index in (2, 3):
            token = make_jwt({"data": {"id": f"user-{index}"}, "exp": 4102444800})
            record, _ = store.add_manual(
                token=token,
                user_id=f"user-{index}",
                refresh_token=f"refresh-{index}",
                token_expires_at=int(time.time()) + 86400,
                device=build_device(),
            )
            account_ids.append(record.id)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code == 400
        assert "InvalidParameter" in response.text
        assert len(seen_tokens) == 1
        assert all(store.get(item).status == "active" for item in account_ids)


def _finish_reason_of(chunks: list[str]) -> str:
    for chunk in chunks:
        if not chunk.startswith("data: {"):
            continue
        for choice in json.loads(chunk[6:].strip())["choices"]:
            if choice.get("finish_reason"):
                return choice["finish_reason"]
    return ""


RUN_COMMAND_SCHEMA = {
    "type": "object",
    "properties": {
        "command": {"type": "string"},
        "run_in_background": {"type": "boolean"},
    },
    "required": ["command"],
}


def test_translator_recovers_fenced_bare_json_call() -> None:
    translator = OpenAIStreamTranslator(
        "test-model",
        tools_expected=True,
        tool_schemas={"RunCommand": RUN_COMMAND_SCHEMA},
    )
    for piece in (
        "编译 v0.46:\n",
        "```json\n",
        '{"command":"gradle :app:assembleRelease","run_in_background":true}',
        "\n```",
    ):
        translator.feed({"event": "output", "data": {"response": piece}})
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    chunks = translator.finalize()
    content, calls = collect_deltas(chunks)
    assert calls == [
        ("RunCommand", {"command": "gradle :app:assembleRelease", "run_in_background": True})
    ]
    assert _finish_reason_of(chunks) == "tool_calls"
    # 非流式内容是最终展示给客户端的正文，围栏块应被剥掉。
    assert translator.result()["choices"][0]["message"]["content"] == "编译 v0.46:"


def test_translator_ambiguous_fenced_call_is_not_stop() -> None:
    schemas = {
        "Bash": {"properties": {"command": {"type": "string"}}, "required": ["command"]},
        "Shell": {"properties": {"command": {"type": "string"}}, "required": ["command"]},
    }
    translator = OpenAIStreamTranslator(
        "test-model", tools_expected=True, tool_schemas=schemas
    )
    chunks = translator.feed(
        {"event": "output", "data": {"response": '```json\n{"command": "ls"}\n```'}}
    )
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    chunks.extend(translator.finalize())
    content, calls = collect_deltas(chunks)
    assert calls == []
    assert "```json" in content
    assert _finish_reason_of(chunks) == "length"


def test_translator_recovers_call_from_reasoning() -> None:
    translator = OpenAIStreamTranslator(
        "test-model",
        tools_expected=True,
        tool_schemas={
            "Read": {
                "type": "object",
                "properties": {"file_path": {"type": "string"}},
                "required": ["file_path"],
            }
        },
    )
    translator.feed(
        {
            "event": "reasoning_delta",
            "data": {
                "delta": (
                    "<tool_call><function=Read><parameter=file_path>a.py"
                    "</parameter></function></tool_call>"
                )
            },
        }
    )
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    chunks = translator.finalize()
    _content, calls = collect_deltas(chunks)
    assert calls == [("Read", {"file_path": "a.py"})]
    assert _finish_reason_of(chunks) == "tool_calls"


def test_translator_dropped_truncated_call_is_length_not_stop() -> None:
    translator = OpenAIStreamTranslator("test-model", tools_expected=True)
    translator.feed(
        {
            "event": "output",
            "data": {"response": '先说一句\n<trae_mouth_tool_call>{"command": "half'},
        }
    )
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    chunks = translator.finalize()
    assert _finish_reason_of(chunks) == "length"


def test_translator_dropped_name_args_call_is_length_not_stop() -> None:
    translator = OpenAIStreamTranslator("test-model", tools_expected=True)
    translator.feed(
        {
            "event": "output",
            "data": {
                "response": (
                    "先说一句\n<tool_call><name>run_command</name>"
                    "<args><command>echo half"
                )
            },
        }
    )
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    chunks = translator.finalize()
    assert _finish_reason_of(chunks) == "length"


def test_translator_streams_plain_text_without_marker_overhead() -> None:
    translator = OpenAIStreamTranslator("test-model", tools_expected=True)
    text = "编译完成，下面开始测试。" * 10
    chunks: list[str] = []
    for char in text:
        chunks.extend(translator.feed({"event": "output", "data": {"response": char}}))
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    chunks.extend(translator.finalize())
    content, calls = collect_deltas(chunks)
    assert content == text
    assert calls == []


def _tool_deltas(chunks: list[str]) -> list[dict]:
    out: list[dict] = []
    for chunk in chunks:
        if not chunk.startswith("data: {"):
            continue
        for choice in json.loads(chunk[6:].strip())["choices"]:
            for call in (choice.get("delta") or {}).get("tool_calls") or []:
                out.append(call)
    return out


def test_translator_emits_native_call_header_before_arguments() -> None:
    schema = {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    }
    translator = OpenAIStreamTranslator(
        "test-model", tools_expected=True, tool_schemas={"get_weather": schema}
    )
    head = translator.feed(
        {
            "event": "tool_call_start",
            "data": {"tool_call": {"id": "call_1", "name": "get_weather"}},
        }
    )
    assert _tool_deltas(head) == [
        {
            "index": 0,
            "id": "call_1",
            "type": "function",
            "function": {"name": "get_weather", "arguments": ""},
        }
    ]
    # 参数随后到达：同一个 index，不再重复 id/name
    translator.feed(
        {
            "event": "tool_call",
            "data": {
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
        }
    )
    translator.feed({"event": "done", "data": {"finish_reason": "tool_calls"}})
    final = translator.finalize()
    assert _tool_deltas(final) == [
        {"index": 0, "function": {"arguments": '{"city":"北京"}'}}
    ]
    assert _finish_reason_of(final) == "tool_calls"
    assert translator.message()["tool_calls"][0]["id"] == "call_1"


def test_translator_ignores_call_header_for_undeclared_tool() -> None:
    translator = OpenAIStreamTranslator(
        "test-model",
        tools_expected=True,
        tool_schemas={"get_weather": {"type": "object", "properties": {}}},
    )
    assert (
        translator.feed(
            {
                "event": "tool_call_start",
                "data": {"tool_call": {"id": "call_x", "name": "not_declared"}},
            }
        )
        == []
    )


def test_translator_keeps_parallel_calls_with_distinct_ids() -> None:
    translator = OpenAIStreamTranslator("test-model", tools_expected=True)
    translator.feed(
        {
            "event": "output",
            "data": {
                "tool_calls": [
                    {
                        "id": "call_a",
                        "type": "function",
                        "function": {
                            "name": "RunCommand",
                            "arguments": '{"command":"ls"}',
                        },
                    },
                    {
                        "id": "call_b",
                        "type": "function",
                        "function": {
                            "name": "RunCommand",
                            "arguments": '{"command":"ls"}',
                        },
                    },
                ]
            },
        }
    )
    translator.feed({"event": "done", "data": {"finish_reason": "tool_calls"}})
    chunks = translator.finalize()
    _content, calls = collect_deltas(chunks)
    # 同名同参但上游给了不同 id：是合法的并行重复调用，不能被去重吞掉
    assert calls == [
        ("RunCommand", {"command": "ls"}),
        ("RunCommand", {"command": "ls"}),
    ]
    ids = [
        call["id"]
        for chunk in chunks
        if chunk.startswith("data: {")
        for choice in json.loads(chunk[6:].strip())["choices"]
        for call in (choice.get("delta") or {}).get("tool_calls") or []
    ]
    assert ids == ["call_a", "call_b"]
    assert _finish_reason_of(chunks) == "tool_calls"


def test_translator_drops_repeated_native_call_id() -> None:
    translator = OpenAIStreamTranslator("test-model", tools_expected=True)
    event = {
        "event": "tool_call",
        "data": {
            "tool_calls": [
                {
                    "id": "call_a",
                    "function": {
                        "name": "RunCommand",
                        "arguments": '{"command":"ls"}',
                    },
                }
            ]
        },
    }
    translator.feed(event)
    translator.feed(event)
    translator.feed({"event": "done", "data": {"finish_reason": "tool_calls"}})
    chunks = translator.finalize()
    _content, calls = collect_deltas(chunks)
    assert calls == [("RunCommand", {"command": "ls"})]


def test_translator_drops_invalid_arguments_but_keeps_text() -> None:
    schema = {
        "type": "object",
        "properties": {"file_path": {"type": "string"}},
        "required": ["file_path"],
    }
    translator = OpenAIStreamTranslator(
        "test-model",
        tools_expected=True,
        tool_schemas={"Read": schema},
        strict_tool_args=True,
    )
    chunks = translator.feed(
        {
            "event": "output",
            "data": {
                "response": "先读一下文件\n",
                "tool_calls": [
                    {"name": "Read", "arguments": '{"file_path": "half'}
                ],
            },
        }
    )
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    chunks.extend(translator.finalize())
    content, calls = collect_deltas(chunks)
    assert calls == []
    assert "先读一下文件" in content
    # 调用被丢弃、正文保留，按未写完收尾，客户端可以继续
    assert _finish_reason_of(chunks) == "length"


def test_status_endpoint_reports_pool(config) -> None:
    content = sse(("output", {"response": "hi"}), ("done", {"finish_reason": "stop"}))
    app, client = make_client(config, content, [])
    with client:
        prepare(app, client)
        data = client.get("/v1/status").json()

    assert data["ok"] is True
    # 版本、运行时长与工具执行方：下游据此判断能力，不用猜
    assert data["version"]
    assert data["uptime_seconds"] >= 0
    assert data["tool_execution"] == "client"
    assert data["tools"]["native_v5"] in (True, False)
    # 公开状态不能带账号统计或并发数
    assert "accounts" not in data
    assert "concurrency" not in data
    assert "user_id" not in str(data)


def test_models_report_endpoints(config) -> None:
    content = sse(("output", {"response": "hi"}), ("done", {"finish_reason": "stop"}))
    app, client = make_client(config, content, [])
    with client:
        prepare(app, client)
        items = client.get("/v1/models", headers=auth(config)).json()["data"]

    entry = next(item for item in items if item["id"] == "ide-test-model")
    assert entry["endpoints"] == ["ide"]


def test_models_list_both_channels(config) -> None:
    app, client = make_client(config, "", [])
    with client:
        prepare(app, client)
        catalog = dict(app.state.catalog_cache.get("ide") or {})
        groups = dict(catalog.get("groups") or {})
        model = dict(groups["ide"]["models"][0])
        groups["solo"] = {
            "label": "Solo",
            "functions": ["solo_agent"],
            "models": [dict(model, functions=["solo_agent"])],
            "model_count": 1,
        }
        catalog["groups"] = groups
        app.state.catalog_cache.put("ide", catalog)
        data = client.get("/v1/models", headers=auth(config)).json()["data"]
        ids = [item["id"] for item in data]
        assert "ide-test-model" in ids
        assert "solo-test-model" in ids
        solo = next(item for item in data if item["id"] == "solo-test-model")
        assert solo["endpoints"] == ["solo"]


def test_plain_model_id_rejected(config) -> None:
    content = sse(("output", {"response": "hi"}), ("done", {"finish_reason": "stop"}))
    app, client = make_client(config, content, [])
    with client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code == 404


def test_account_can_stop_serving_models(config) -> None:
    from tests.test_api import setup_admin

    content = sse(("output", {"response": "hi"}), ("done", {"finish_reason": "stop"}))
    app, client = make_client(config, content, [])
    with client:
        admin_headers = setup_admin(client)
        account_id = prepare(app, client)
        patched = client.patch(
            f"/admin/api/accounts/{account_id}",
            headers=admin_headers,
            json={"model_requests_enabled": False},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["account"]["model_requests_enabled"] is False
        # 关闭后不再对外供模型，但账号本身仍是启用状态
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code == 503
        assert app.state.accounts.get(account_id).status == "active"


def test_credits_exhausted_detection() -> None:
    from app.api.openai_routes import _credits_exhausted

    assert _credits_exhausted(Exception("Your requests have exceeded the quota."))
    assert _credits_exhausted(Exception("积分不足，请充值"))
    assert not _credits_exhausted(Exception("rate limited"))


def test_api_key_account_binding_is_enforced(config) -> None:
    from tests.test_api import setup_admin

    content = sse(("output", {"response": "hi"}), ("done", {"finish_reason": "stop"}))
    app, client = make_client(config, content, [])
    with client:
        admin_headers = setup_admin(client)
        account_id = prepare(app, client)
        created = client.post(
            "/admin/api/keys",
            headers=admin_headers,
            json={"name": "bound"},
        ).json()
        token = created["token"]
        headers = {"Authorization": f"Bearer {token}"}
        payload = {
            "model": "ide-test-model",
            "messages": [{"role": "user", "content": "hi"}],
        }

        # 绑定到不存在的账号：创建/修改都直接拒绝，避免出现不可用的 Key
        rejected = client.patch(
            f"/admin/api/keys/{created['key']['id']}",
            headers=admin_headers,
            json={"allowed_accounts": ["acc_missing"]},
        )
        assert rejected.status_code == 400, rejected.text
        assert "账号不存在" in rejected.text

        # 绑定到真实账号后可用
        patched = client.patch(
            f"/admin/api/keys/{created['key']['id']}",
            headers=admin_headers,
            json={"allowed_accounts": [account_id]},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["key"]["allowed_accounts"] == [account_id]

        # 绑定的账号全部不可用时严格 503，不回落其他账号
        client.post(
            f"/admin/api/accounts/{account_id}/disable", headers=admin_headers
        )
        blocked = client.post("/v1/chat/completions", headers=headers, json=payload)
        assert blocked.status_code == 503, blocked.text
        assert "no allowed account" in blocked.text
        client.post(f"/admin/api/accounts/{account_id}/enable", headers=admin_headers)

        allowed = client.post("/v1/chat/completions", headers=headers, json=payload)
        assert allowed.status_code == 200, allowed.text

        # 清空绑定 = 恢复全部账号
        cleared = client.patch(
            f"/admin/api/keys/{created['key']['id']}",
            headers=admin_headers,
            json={"allowed_accounts": []},
        )
        assert cleared.json()["key"]["allowed_accounts"] == []


def test_api_key_pool_isolates_accounts(config) -> None:
    from tests.test_api import setup_admin

    content = sse(("output", {"response": "hi"}), ("done", {"finish_reason": "stop"}))
    app, client = make_client(config, content, [])
    with client:
        admin_headers = setup_admin(client)
        first = prepare(app, client)
        other, _ = app.state.accounts.add_manual(
            token=make_jwt({"data": {"id": "user-2"}, "exp": 4102444800}),
            user_id="user-2",
            refresh_token="refresh-2",
            token_expires_at=int(time.time()) + 86400,
            device=build_device(),
        )
        second = other.id
        pools = app.state.pools

        # 管理接口：建池、改名、查列表
        pool_a = client.post(
            "/admin/api/pools", headers=admin_headers, json={"name": "池 A"}
        ).json()["pool"]
        assert client.post(
            "/admin/api/pools", headers=admin_headers, json={"name": "池 A"}
        ).status_code == 400
        pool_b = client.post(
            "/admin/api/pools", headers=admin_headers, json={"name": "池 B"}
        ).json()["pool"]
        client.patch(
            f"/admin/api/accounts/{first}", headers=admin_headers, json={"pool_id": pool_a["id"]}
        )
        client.patch(
            f"/admin/api/accounts/{second}", headers=admin_headers, json={"pool_id": pool_b["id"]}
        )
        assert client.patch(
            f"/admin/api/accounts/{first}",
            headers=admin_headers,
            json={"pool_id": "pool_missing"},
        ).status_code == 404
        listed = {item["id"]: item for item in client.get("/admin/api/pools").json()["pools"]}
        assert (listed[pool_a["id"]]["account_count"], listed[pool_b["id"]]["account_count"]) == (1, 1)
        accounts_now = {
            item["id"]: item["pool_id"]
            for item in client.get("/admin/api/accounts").json()["accounts"]
        }
        assert accounts_now == {first: pool_a["id"], second: pool_b["id"]}

        # 密钥选池：不存在的池直接拒绝
        rejected = client.post(
            "/admin/api/keys", headers=admin_headers, json={"name": "bad", "pool_id": "pool_x"}
        )
        assert rejected.status_code == 404
        key_a = client.post(
            "/admin/api/keys", headers=admin_headers, json={"name": "a", "pool_id": pool_a["id"]}
        ).json()
        key_b = client.post(
            "/admin/api/keys", headers=admin_headers, json={"name": "b", "pool_id": pool_b["id"]}
        ).json()
        assert key_a["key"]["pool_id"] == pool_a["id"]

        def served(key_id: str) -> list[str]:
            with app.state.db.read() as conn:
                rows = conn.execute(
                    "SELECT account_id FROM usage_events WHERE api_key_id = ? "
                    "AND status = 200 ORDER BY id",
                    (key_id,),
                ).fetchall()
            return [row["account_id"] for row in rows]

        payload = {"model": "ide-test-model", "messages": [{"role": "user", "content": "hi"}]}
        headers_a = {"Authorization": f"Bearer {key_a['token']}"}
        headers_b = {"Authorization": f"Bearer {key_b['token']}"}
        for index in range(3):
            assert client.post(
                "/v1/chat/completions",
                headers={**headers_a, "X-Conversation-Id": f"conv-a-{index}"},
                json=payload,
            ).status_code == 200
            assert client.post(
                "/v1/chat/completions",
                headers={**headers_b, "X-Conversation-Id": f"conv-b-{index}"},
                json=payload,
            ).status_code == 200
        # 各自只用自己池里的账号，多个对话也不会串到另一个池
        assert served(key_a["key"]["id"]) == [first] * 3
        assert served(key_b["key"]["id"]) == [second] * 3

        # 池 A 的账号停用：密钥 A 严格 503，不借池 B 的账号；密钥 B 不受影响
        client.post(f"/admin/api/accounts/{first}/disable", headers=admin_headers)
        blocked = client.post("/v1/chat/completions", headers=headers_a, json=payload)
        assert blocked.status_code == 503, blocked.text
        assert "no allowed account" in blocked.text
        assert client.post("/v1/chat/completions", headers=headers_b, json=payload).status_code == 200
        client.post(f"/admin/api/accounts/{first}/enable", headers=admin_headers)

        # 账号移到别的池：原池空了就 503，新池的密钥两个账号都能用
        client.patch(
            f"/admin/api/accounts/{first}", headers=admin_headers, json={"pool_id": pool_b["id"]}
        )
        assert client.post("/v1/chat/completions", headers=headers_a, json=payload).status_code == 503
        seen_b = set()
        for index in range(4):
            client.post(
                "/v1/chat/completions",
                headers={**headers_b, "X-Conversation-Id": f"conv-c-{index}"},
                json=payload,
            )
            seen_b.update(served(key_b["key"]["id"]))
        assert seen_b == {first, second}

        # 还有密钥在用的池不能删
        assert client.delete(
            f"/admin/api/pools/{pool_a['id']}", headers=admin_headers
        ).status_code == 409
        # 密钥改回全部账号后可删；池里的账号回到未分组
        cleared = client.patch(
            f"/admin/api/keys/{key_a['key']['id']}", headers=admin_headers, json={"pool_id": ""}
        )
        assert cleared.json()["key"]["pool_id"] == ""
        removed = client.delete(f"/admin/api/pools/{pool_a['id']}", headers=admin_headers)
        assert removed.status_code == 200 and removed.json()["moved"] == 0
        # 密钥 B 改选池 A 失败：池已不存在
        assert client.patch(
            f"/admin/api/keys/{key_b['key']['id']}",
            headers=admin_headers,
            json={"pool_id": pool_a["id"]},
        ).status_code == 404
        still_used = client.delete(f"/admin/api/pools/{pool_b['id']}", headers=admin_headers)
        assert still_used.status_code == 409
        client.patch(
            f"/admin/api/keys/{key_b['key']['id']}", headers=admin_headers, json={"pool_id": ""}
        )
        removed_b = client.delete(f"/admin/api/pools/{pool_b['id']}", headers=admin_headers)
        assert removed_b.json()["moved"] == 2
        assert app.state.accounts.get(first).pool_id == ""
        assert pools.list() == []


def test_v1_invalid_json_uses_openai_error_shape(config) -> None:
    app, client = make_client(config, b"", [])
    with client:
        response = client.post(
            "/v1/chat/completions",
            content=b"{not-json",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {app.state.config.api_key}",
            },
        )
        assert response.status_code == 400, response.text
        body = response.json()
        assert set(body) == {"error"}
        assert body["error"]["type"] == "invalid_request_error"


def test_response_history_is_scoped_to_api_key() -> None:
    from app.api import responses_routes

    history = responses_routes.HISTORY
    history.clear()
    history.put(
        "resp_scope",
        previous="",
        messages=[{"role": "user", "content": "hi"}],
        assistant={"role": "assistant", "content": "hello"},
        response={"id": "resp_scope"},
        api_key_id="key-a",
    )
    assert history.get("resp_scope", "key-a") is not None
    # 另一个 Key 不能续接或回查别人的响应
    assert history.get("resp_scope", "key-b") is None
    assert history.response("resp_scope", "key-b") is None
    assert history.response("resp_scope", "key-a") is not None
    history.clear()


def test_translator_respects_max_tokens() -> None:
    translator = OpenAIStreamTranslator("test-model", max_tokens=5)
    chunks: list[str] = []
    chunks.extend(
        translator.feed(
            {"event": "output", "data": {"response": "你好世界" * 10}}
        )
    )
    translator.feed({"event": "done", "data": {"finish_reason": "stop"}})
    chunks.extend(translator.finalize())
    text, _calls = collect_deltas(chunks)
    assert len(text) <= 5
    assert '"finish_reason": "length"' in "".join(chunks)


def test_chat_rejects_empty_messages(config) -> None:
    app, client = make_client(config, b"", [])
    with client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "ide-test-model", "messages": []},
            headers={"Authorization": f"Bearer {app.state.config.api_key}"},
        )
        assert response.status_code == 400
        assert set(response.json()) == {"error"}


def test_chat_rejects_undeclared_tool_choice(config) -> None:
    app, client = make_client(config, b"", [])
    with client:
        response = client.post(
            "/v1/chat/completions",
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
                "tool_choice": {
                    "type": "function",
                    "function": {"name": "missing_tool"},
                },
            },
            headers={"Authorization": f"Bearer {app.state.config.api_key}"},
        )
        assert response.status_code == 400
        assert "missing_tool" in str(response.json())


def test_required_is_relaxed_when_tool_result_present(config) -> None:
    content = sse(
        ("output", {"response": "done"}),
        ("done", {"finish_reason": "stop"}),
    )
    app, client = make_client(config, content, [])
    with client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers=auth(config),
            json={
                "model": "ide-test-model",
                "messages": [
                    {"role": "user", "content": "hi"},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": "{}",
                                },
                            }
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call_1", "content": "sunny"},
                ],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "get_weather",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
                "tool_choice": "required",
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["choices"][0]["finish_reason"] == "stop"


def test_chat_unknown_model_is_404(config) -> None:
    from tests.test_api import setup_admin

    app, client = make_client(config, b"", [])
    with client:
        setup_admin(client)
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "no-such-model-xyz",
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers={"Authorization": f"Bearer {app.state.config.api_key}"},
        )
        assert response.status_code == 404
        body = response.json()
        assert body["error"]["code"] == 404
        # 不再把可用模型清单回显给客户端
        assert "available examples" not in str(body)


def test_responses_result_respects_max_output_tokens() -> None:
    from app.api import responses_routes

    payload = {
        "choices": [
            {
                "message": {"content": "你好世界" * 10},
                "finish_reason": "stop",
            }
        ]
    }
    result = responses_routes.encode_result(payload, "test-model", max_output_tokens=5)
    assert result["status"] == "incomplete"
    assert result["incomplete_details"] == {"reason": "max_output_tokens"}
    text = result["output"][0]["content"][0]["text"]
    assert len(text) <= 5


def test_history_budget_uses_model_context_and_measured_ratio() -> None:
    from app.api import openai_routes

    class _Config:
        def __init__(self, value: int = 0) -> None:
            self.native_history_chars = value

    openai_routes._HISTORY_RATIOS.clear()
    resolved = {"entry": {"max_context": 1_000_000}}

    budget, ratio, source, context = openai_routes._history_char_budget(
        _Config(), "conv-a", resolved
    )
    assert (context, ratio, source) == (1_000_000, 1.6, "default")
    assert budget == int(1_000_000 * 0.995 * 1.6)

    openai_routes.remember_history_ratio("conv-a", 290_000, 100_000)
    budget, ratio, source, _ = openai_routes._history_char_budget(
        _Config(), "conv-a", resolved
    )
    assert (ratio, source) == (2.9, "measured")
    assert budget == int(1_000_000 * 0.995 * 2.9)

    # 显式设置的环境变量当硬顶
    capped = openai_routes._history_char_budget(_Config(1_200_000), "conv-a", resolved)
    assert capped[0] == 1_200_000
    # 目录里没有上下文时按 100 万算
    _, _, _, context = openai_routes._history_char_budget(_Config(), "conv-b", {})
    assert context == 1_000_000
    openai_routes._HISTORY_RATIOS.clear()


def test_history_budget_prefers_prompt_max_tokens() -> None:
    """目录给了 prompt_max_tokens 就按它 ×98%；没有才回退 max_context ×99.5%。

    目录里的 prompt_max_tokens 已经是 max_context 扣掉输出预留后的输入上限
    （1000000 − 64000 = 936000）。按 max_context ×99.5% 会算到上限之外，
    整段重放时上游直接返回空响应。
    """

    from app.api import openai_routes

    class _Config:
        def __init__(self, value: int = 0) -> None:
            self.native_history_chars = value

    openai_routes._HISTORY_RATIOS.clear()
    resolved = {
        "entry": {"max_context": 1_000_000, "prompt_max_tokens": 936_000}
    }
    budget, _, _, context = openai_routes._history_char_budget(
        _Config(), "conv-p", resolved
    )
    assert context == 936_000
    assert budget == int(936_000 * 0.98 * 1.6)
    # 必须严格小于按 max_context 算出的值，否则整段重放会超上游输入上限
    assert budget < int(1_000_000 * 0.995 * 1.6)

    limit, share = openai_routes._history_token_budget(resolved)
    assert (limit, share) == (936_000, 0.98)
    openai_routes._HISTORY_RATIOS.clear()


def test_prompt_token_limit_subtracts_output_reserve() -> None:
    from app.api import openai_routes

    assert (
        openai_routes._prompt_token_limit(
            {"entry": {"prompt_max_tokens": 936_000, "max_context": 1_000_000}}
        )
        == 936_000
    )
    # 目录没给 prompt_max_tokens 时用 max_context 减输出预留
    assert (
        openai_routes._prompt_token_limit(
            {"entry": {"max_context": 1_000_000, "max_output": 64_000}}
        )
        == 936_000
    )
    assert openai_routes._prompt_token_limit({}) == 1_000_000


def test_native_trim_budget_uses_ratio_and_zero_disables() -> None:
    """原生通道预算：0 不裁；正比例按实测字符/token 换算。"""

    from app.api import openai_routes

    prompt = "x" * 2_600_000

    # 占比 0 且没有手动硬顶：完全不裁，交给上游决定
    budget, need_trim = openai_routes._native_trim_budget(prompt, 0, 0, 3.08)
    assert (budget, need_trim) == (len(prompt), False)

    # 819k token × 实测 3.08 字符/token ≈ 252 万字符，超过就裁
    budget, need_trim = openai_routes._native_trim_budget(
        prompt, 819_000, 0, 3.08
    )
    assert need_trim is True
    assert budget == int(819_000 * 3.08)

    # 没有实测时按内容估算，但英文内容最多按 3.0 字符/token
    budget, need_trim = openai_routes._native_trim_budget(prompt, 700_000, 0, 0.0)
    assert need_trim is True
    assert budget == int(700_000 * 3.0)

    # 手动字符硬顶优先于比例算出的预算
    budget, need_trim = openai_routes._native_trim_budget(
        prompt, 819_000, 1_500_000, 3.08
    )
    assert need_trim is True
    assert budget == 1_500_000


def test_inline_remote_images_replaces_success_keeps_failure(monkeypatch) -> None:
    """远程图片：下载成功换成 data URL，失败保留原地址不阻断请求。"""

    from app.api import openai_routes
    from app.upstream import ide_upload

    async def fake(url: str, *, transport=None) -> str:
        if url.endswith("/ok.png"):
            return "data:image/png;base64,QUJD"
        return ""

    monkeypatch.setattr(ide_upload, "remote_image_data_url", fake)
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "看图"},
                {
                    "type": "image_url",
                    "image_url": {"url": "https://img.example/ok.png"},
                },
                {
                    "type": "input_image",
                    "image_url": "https://img.example/bad.png",
                },
            ],
        }
    ]
    asyncio.run(openai_routes._inline_remote_images(messages))
    content = messages[0]["content"]
    assert content[1]["image_url"]["url"] == "data:image/png;base64,QUJD"
    assert content[2]["image_url"] == "https://img.example/bad.png"


def test_chat_inlines_remote_images_before_text_channel(
    config, monkeypatch
) -> None:
    """文本通道同样要拿到下载后的图片，不能把外链原样丢给上游。"""

    from app.upstream import ide_upload

    seen: list[dict] = []
    content = sse(
        ("output", {"response": "看到了"}),
        ("token_usage", {"prompt_tokens": 3, "completion_tokens": 2}),
        ("done", {"finish_reason": "stop"}),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "img.example":
            return httpx.Response(
                200,
                headers={"content-type": "image/png"},
                content=b"\x89PNG\r\n\x1a\nfake",
            )
        if request.url.path.endswith("/llm_raw_chat"):
            seen.append(json.loads(request.content))
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=content,
            )
        return httpx.Response(500, text="unexpected request")

    # 测试域名不解析，跳过真实 DNS
    monkeypatch.setattr(ide_upload, "_host_is_public", lambda host: True)
    config.api_key = "test-key"
    app = create_app(config, transport=httpx.MockTransport(handler))
    client = TestClient(app)
    with client:
        prepare(app, client)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "看图"},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": "https://img.example/a.png"
                                },
                            },
                        ],
                    }
                ],
            },
        )
        assert response.status_code == 200, response.text
        assert seen, "text channel request missing"
        urls = [
            part["image_url"]["url"]
            for message in seen[-1]["messages"]
            if isinstance(message.get("content"), list)
            for part in message["content"]
            if isinstance(part, dict) and part.get("type") == "image_url"
        ]
        assert urls and urls[0].startswith("data:image/png;base64,")


def test_history_ratio_is_clamped() -> None:
    from app.api import openai_routes

    openai_routes._HISTORY_RATIOS.clear()
    openai_routes.remember_history_ratio("c", 10, 100)
    assert openai_routes._HISTORY_RATIOS["c"][0] == 1.2
    openai_routes.remember_history_ratio("c", 1000, 100)
    assert openai_routes._HISTORY_RATIOS["c"][0] == 4.0
    openai_routes._HISTORY_RATIOS.clear()


def test_switch_replay_is_capped_and_ignores_stale_state(config) -> None:
    """换号后的整段重放一次请求里只放行一次；过期状态不算归属。"""

    from app.api import openai_routes
    from app.db import Database
    from app.upstream import native_agent

    db = Database(config.db_path)
    db.migrate()
    sessions = native_agent.NativeSessionStore(db)

    # 没有状态：这是新会话，不拦
    assert openai_routes._state_owner_accounts(sessions, "k") == set()
    assert openai_routes._switch_replay_blocked(set(), "acc-2", 9) is False

    sessions.save(
        native_agent.NativeSession(
            conversation_key="k",
            conversation_id="c1",
            task_id="t1",
            account_id="acc-1",
            pending=[{"id": "x", "name": "read_file", "arguments": "{}"}],
        )
    )
    owners = openai_routes._state_owner_accounts(sessions, "k")
    assert owners == {"acc-1"}
    # 状态就在这个账号上：永远不拦
    assert openai_routes._switch_replay_blocked(owners, "acc-1", 9) is False
    # 状态在别的账号上：第一次放行（整段重放），第二次拦
    assert openai_routes._switch_replay_blocked(owners, "acc-2", 0) is False
    assert (
        openai_routes._switch_replay_blocked(
            owners, "acc-2", openai_routes.MAX_SWITCH_REPLAYS
        )
        is True
    )

    # 过期的状态续不上、本来就要整段重放，不算归属
    stale = int(time.time()) - 7200
    with db.tx() as conn:
        conn.execute(
            "UPDATE native_sessions SET updated_at = ? WHERE conversation_key = ?",
            (stale, "k"),
        )
    assert openai_routes._state_owner_accounts(sessions, "k", 3600) == set()
    assert openai_routes._state_owner_accounts(sessions, "k", 0) == {"acc-1"}
