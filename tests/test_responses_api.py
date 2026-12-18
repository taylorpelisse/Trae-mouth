from __future__ import annotations

import json
import time

import httpx
from fastapi.testclient import TestClient

from app.accounts.models import build_device
from app.api import responses_routes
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


def make_client(config, content: bytes, seen: list[dict] | None = None):
    config.api_key = "test-key"
    config.native_tools = False
    seen = seen if seen is not None else []
    responses_routes.HISTORY.clear()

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


WEATHER_TOOL = {
    "type": "function",
    "name": "get_weather",
    "description": "查询城市天气",
    "parameters": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
}


def text_content() -> bytes:
    return sse(
        ("output", {"response": "你好呀"}),
        ("done", {"finish_reason": "stop"}),
    )


# ---------------------------------------------------------------------------
# 请求转换


def test_to_chat_request_string_input_and_instructions() -> None:
    payload = responses_routes.to_chat_request(
        {
            "model": "gpt-5",
            "instructions": "你是助手",
            "input": "你好",
        }
    )
    assert payload["model"] == "gpt-5"
    assert payload["messages"] == [
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": "你好"},
    ]
    assert payload["stream"] is False


def test_to_chat_request_groups_function_calls() -> None:
    payload = responses_routes.to_chat_request(
        {
            "model": "m",
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "查天气"}]},
                {
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "get_weather",
                    "arguments": '{"city":"北京"}',
                },
                {
                    "type": "function_call",
                    "call_id": "call_2",
                    "name": "get_weather",
                    "arguments": '{"city":"上海"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_1",
                    "output": "晴",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_2",
                    "output": "雨",
                },
                {"role": "user", "content": "总结"},
            ],
        }
    )
    messages = payload["messages"]
    assert messages[0] == {"role": "user", "content": "查天气"}
    assert messages[1]["role"] == "assistant"
    assert [call["id"] for call in messages[1]["tool_calls"]] == ["call_1", "call_2"]
    assert messages[2] == {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": "晴",
    }
    assert messages[3] == {
        "role": "tool",
        "tool_call_id": "call_2",
        "content": "雨",
    }
    assert messages[4] == {"role": "user", "content": "总结"}


def test_to_chat_request_custom_tool_call_continuation() -> None:
    payload = responses_routes.to_chat_request(
        {
            "model": "m",
            "input": [
                {
                    "type": "custom_tool_call",
                    "call_id": "call_c",
                    "name": "apply_patch",
                    "input": "*** Begin Patch",
                },
                {
                    "type": "custom_tool_call_output",
                    "call_id": "call_c",
                    "output": "done",
                },
            ],
        }
    )
    messages = payload["messages"]
    call = messages[0]["tool_calls"][0]
    assert call["id"] == "call_c"
    assert json.loads(call["function"]["arguments"]) == {"input": "*** Begin Patch"}
    assert messages[1] == {
        "role": "tool",
        "tool_call_id": "call_c",
        "content": "done",
    }


def test_to_chat_request_tools_and_choice() -> None:
    payload = responses_routes.to_chat_request(
        {
            "model": "m",
            "input": "hi",
            "tools": [
                WEATHER_TOOL,
                {"type": "web_search"},
            ],
            "tool_choice": {"type": "function", "name": "get_weather"},
            "parallel_tool_calls": False,
            "reasoning": {"effort": "high"},
        }
    )
    assert len(payload["tools"]) == 1
    assert payload["tools"][0]["function"]["name"] == "get_weather"
    assert payload["tools"][0]["function"]["parameters"]["required"] == ["city"]
    assert payload["tool_choice"] == {
        "type": "function",
        "function": {"name": "get_weather"},
    }
    assert payload["parallel_tool_calls"] is False
    assert payload["reasoning_effort"] == "high"


def test_tool_choice_string_mapping() -> None:
    assert responses_routes._to_tool_choice("auto") == "auto"
    assert responses_routes._to_tool_choice("required") == "required"
    assert responses_routes._to_tool_choice("none") == "none"
    assert responses_routes._to_tool_choice("bogus") is None


def test_to_chat_request_converts_image_part() -> None:
    payload = responses_routes.to_chat_request(
        {
            "model": "m",
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "看图"},
                        {
                            "type": "input_image",
                            "image_url": "data:image/png;base64,AAA",
                        },
                    ],
                }
            ],
        }
    )
    content = payload["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "看图"}
    assert content[1]["image_url"]["url"] == "data:image/png;base64,AAA"


# ---------------------------------------------------------------------------
# 流式编码器


def test_encoder_emits_responses_event_sequence() -> None:
    encoder = responses_routes.ResponsesStreamEncoder("test-model")
    chunks: list[str] = []
    chunks.extend(encoder.start())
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
        "response.created",
        "response.in_progress",
        "response.output_item.added",
        "response.content_part.added",
        "response.output_text.delta",
        "response.output_item.added",
        "response.function_call_arguments.delta",
        "response.output_text.done",
        "response.content_part.done",
        "response.output_item.done",
        "response.function_call_arguments.done",
        "response.output_item.done",
        "response.completed",
    ]
    sequences = [data["sequence_number"] for _name, data in events]
    assert sequences == sorted(sequences)
    completed = events[-1][1]["response"]
    assert completed["status"] == "completed"
    assert completed["usage"] == {
        "input_tokens": 10,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": 5,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 15,
    }
    kinds = [item["type"] for item in completed["output"]]
    assert kinds == ["message", "function_call"]
    call = completed["output"][1]
    assert call["call_id"] == "call_1"
    assert call["name"] == "get_weather"
    assert call["arguments"] == '{"city":"北京"}'


def test_encoder_emits_error_and_skips_completed() -> None:
    encoder = responses_routes.ResponsesStreamEncoder("test-model")
    chunks = encoder.start()
    chunks.extend(
        encoder.feed({"error": {"message": "upstream exploded", "type": "x"}})
    )
    assert encoder.finish() == []
    events = parse_stream("".join(chunks))
    assert events[-1][0] == "error"
    assert events[-1][1]["message"] == "upstream exploded"


def test_responses_reasoning_item_and_stream() -> None:
    result = responses_routes.encode_result(
        {
            "choices": [
                {
                    "message": {
                        "content": "answer",
                        "reasoning_content": "think",
                    },
                    "finish_reason": "stop",
                }
            ]
        },
        "test-model",
    )
    assert [item["type"] for item in result["output"]] == [
        "reasoning",
        "message",
    ]
    assert result["output"][0]["summary"] == [
        {"type": "summary_text", "text": "think"}
    ]

    encoder = responses_routes.ResponsesStreamEncoder("test-model")
    chunks = encoder.start()
    for delta in ("th", "ink"):
        chunks.extend(
            encoder.feed(
                {"choices": [{"delta": {"reasoning_content": delta}}]}
            )
        )
    chunks.extend(
        encoder.feed({"choices": [{"delta": {"content": "answer"}}]})
    )
    chunks.extend(
        encoder.feed(
            {
                "choices": [{"delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            }
        )
    )
    chunks.extend(encoder.finish())
    events = parse_stream("".join(chunks))
    names = [name for name, _data in events]
    assert "response.reasoning_summary_part.added" in names
    assert names.count("response.reasoning_summary_text.delta") == 2
    assert "response.reasoning_summary_text.done" in names
    assert "response.reasoning_summary_part.done" in names
    completed = events[-1][1]["response"]
    assert [item["type"] for item in completed["output"]] == [
        "reasoning",
        "message",
    ]
    assert completed["output"][0]["summary"][0]["text"] == "think"


# ---------------------------------------------------------------------------
# 端到端


def test_responses_non_stream_text(config) -> None:
    app, client = make_client(config, text_content())
    with client:
        prepare(app)
        response = client.post(
            "/v1/responses",
            headers=headers(),
            json={"model": "ide-test-model", "input": "打个招呼"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["object"] == "response"
        assert body["status"] == "completed"
        assert body["output"][0]["type"] == "message"
        assert body["output"][0]["content"][0] == {
            "type": "output_text",
            "text": "你好呀",
            "annotations": [],
        }
        assert responses_routes.HISTORY.get(body["id"]) == [
            {"role": "user", "content": "打个招呼"},
            {"role": "assistant", "content": "你好呀"},
        ]


def test_responses_non_stream_tool_call(config) -> None:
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
            "/v1/responses",
            headers=headers(),
            json={
                "model": "ide-test-model",
                "input": "北京天气",
                "tools": [WEATHER_TOOL],
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        call = body["output"][0]
        assert call["type"] == "function_call"
        assert call["call_id"] == "call_1"
        assert call["name"] == "get_weather"
        assert call["arguments"] == '{"city":"北京"}'
        assert json.loads(call["arguments"]) == {"city": "北京"}
        assert body["status"] == "completed"


def test_responses_stream_emits_typed_events(config) -> None:
    app, client = make_client(config, text_content())
    with client:
        prepare(app)
        response = client.post(
            "/v1/responses",
            headers=headers(),
            json={"model": "ide-test-model", "input": "打个招呼", "stream": True},
        )
        assert response.status_code == 200, response.text
        assert "[DONE]" not in response.text
        events = parse_stream(response.text)
    names = [name for name, _data in events]
    assert names[0] == "response.created"
    assert names[-1] == "response.completed"
    text = "".join(
        data["delta"]
        for name, data in events
        if name == "response.output_text.delta"
    )
    assert text == "你好呀"


def test_previous_response_id_replays_history(config) -> None:
    seen: list[dict] = []
    app, client = make_client(config, text_content(), seen)
    with client:
        prepare(app)
        first = client.post(
            "/v1/responses",
            headers=headers(),
            json={"model": "ide-test-model", "input": "你好"},
        )
        assert first.status_code == 200, first.text
        response_id = first.json()["id"]

        second = client.post(
            "/v1/responses",
            headers=headers(),
            json={
                "model": "ide-test-model",
                "input": "继续",
                "previous_response_id": response_id,
            },
        )
        assert second.status_code == 200, second.text
        assert second.json()["previous_response_id"] == response_id

    # 续轮请求必须把上一轮的问答一起带给上游
    replayed = json.dumps(seen[-1]["messages"], ensure_ascii=False)
    assert "你好" in replayed
    assert "你好呀" in replayed
    assert "继续" in replayed


def test_previous_response_id_unknown_returns_error(config) -> None:
    app, client = make_client(config, text_content())
    with client:
        prepare(app)
        response = client.post(
            "/v1/responses",
            headers=headers(),
            json={
                "model": "ide-test-model",
                "input": "继续",
                "previous_response_id": "resp_missing",
            },
        )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["type"] == "invalid_request_error"
    assert "resp_missing" in body["error"]["message"]


def test_store_false_skips_history(config) -> None:
    app, client = make_client(config, text_content())
    with client:
        prepare(app)
        response = client.post(
            "/v1/responses",
            headers=headers(),
            json={"model": "ide-test-model", "input": "你好", "store": False},
        )
        assert response.status_code == 200, response.text
        assert responses_routes.HISTORY.get(response.json()["id"]) is None


def test_responses_without_account_returns_error_envelope(config) -> None:
    app, client = make_client(config, text_content())
    with client:
        response = client.post(
            "/v1/responses",
            headers=headers(),
            json={"model": "ide-test-model", "input": "hi"},
        )
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["type"] == "api_error"
    assert "no active account" in body["error"]["message"]


def test_responses_rejects_invalid_key(config) -> None:
    app, client = make_client(config, text_content())
    with client:
        response = client.post(
            "/v1/responses",
            headers={"x-api-key": "wrong"},
            json={"model": "ide-test-model", "input": "hi"},
        )
    assert response.status_code == 401
    assert response.json()["error"]["type"] == "authentication_error"


def test_history_prunes_expired_entries() -> None:
    history = responses_routes.ResponseHistory(ttl=1, capacity=2)
    history.put(
        "resp_a",
        previous="",
        messages=[{"role": "user", "content": "a"}],
        assistant={"role": "assistant", "content": "b"},
        response={"id": "resp_a"},
    )
    assert history.get("resp_a") == [
        {"role": "user", "content": "a"},
        {"role": "assistant", "content": "b"},
    ]
    history._items["resp_a"]["saved"] = time.time() - 10
    assert history.get("resp_a") is None
    for index in range(4):
        history.put(
            f"resp_{index}",
            previous="",
            messages=[{"role": "user", "content": str(index)}],
            assistant=None,
            response=None,
        )
    assert len(history._items) <= 2


def test_history_stores_only_turn_delta() -> None:
    # 这个用例只验证内存内的链式还原，不接 SQLite
    responses_routes.bind_db(None)
    history = responses_routes.ResponseHistory()
    history.put(
        "resp_1",
        previous="",
        messages=[{"role": "user", "content": "一"}],
        assistant={"role": "assistant", "content": "答一"},
        response={"id": "resp_1"},
    )
    history.put(
        "resp_2",
        previous="resp_1",
        messages=[{"role": "user", "content": "二"}],
        assistant={"role": "assistant", "content": "答二"},
        response={"id": "resp_2"},
    )
    # 只存本轮新增，不存整段历史：长链续轮内存与总消息数成正比
    assert history._items["resp_2"]["messages"] == [
        {"role": "user", "content": "二"}
    ]
    assert history.get("resp_2") == [
        {"role": "user", "content": "一"},
        {"role": "assistant", "content": "答一"},
        {"role": "user", "content": "二"},
        {"role": "assistant", "content": "答二"},
    ]
    assert history.response("resp_1") == {"id": "resp_1"}
    # 父节点被淘汰后链断开，按未找到处理，避免回放残缺历史
    history._items.pop("resp_1")
    assert history.get("resp_2") is None


def test_history_survives_restart_via_sqlite(config) -> None:
    # 续轮历史写进 SQLite：进程重启（内存清空）后仍能沿链还原
    content = text_content()
    app, client = make_client(config, content)
    with client:
        prepare(app)
        first = client.post(
            "/v1/responses",
            headers=headers(),
            json={"model": "ide-test-model", "input": "一"},
        )
        assert first.status_code == 200, first.text
        response_id = first.json()["id"]
        responses_routes.HISTORY.clear()
        restored = responses_routes.ResponseHistory().get(response_id)
    assert restored is not None
    assert restored[0] == {"role": "user", "content": "一"}


def test_merge_history_dedupes_prefix() -> None:
    history = [
        {"role": "user", "content": "一"},
        {"role": "assistant", "content": "答一"},
    ]
    merged = responses_routes.merge_history(
        history, history + [{"role": "user", "content": "二"}]
    )
    # 客户端同时传 previous_response_id 和完整历史时不能重复前置
    assert merged == [*history, {"role": "user", "content": "二"}]
    assert responses_routes.merge_history(
        history, [{"role": "user", "content": "二"}]
    ) == [*history, {"role": "user", "content": "二"}]
    assert responses_routes.merge_history(history, history) == history


def test_custom_tool_converted_to_function() -> None:
    body = {
        "model": "m",
        "input": "hi",
        "tools": [
            {
                "type": "custom",
                "name": "apply_patch",
                "description": "Patch files",
                "format": {"type": "grammar", "definition": "start: patch"},
            }
        ],
    }
    payload = responses_routes.to_chat_request(body)
    function = payload["tools"][0]["function"]
    assert function["name"] == "apply_patch"
    assert function["parameters"]["required"] == ["input"]
    assert "start: patch" in function["description"]
    assert responses_routes.custom_tool_names(body) == {"apply_patch"}


def test_custom_tool_encode_result_is_custom_call() -> None:
    result = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "function": {
                                "name": "apply_patch",
                                "arguments": '{"input":"*** Begin Patch"}',
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    body = responses_routes.encode_result(
        result, "m", custom_tools={"apply_patch"}
    )
    item = body["output"][0]
    assert item["type"] == "custom_tool_call"
    assert item["call_id"] == "call_1"
    assert item["input"] == "*** Begin Patch"


def test_encoder_emits_custom_tool_input_events() -> None:
    encoder = responses_routes.ResponsesStreamEncoder(
        "m", custom_tools={"apply_patch"}
    )
    chunks = encoder.start()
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
                                    "function": {"name": "apply_patch", "arguments": ""},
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
                                        "arguments": (
                                            '{"input":"*** Begin Patch\\n*** End Patch"}'
                                        )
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
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}
        )
    )
    chunks.extend(encoder.finish())
    events = parse_stream("".join(chunks))
    names = [name for name, _data in events]
    assert "response.custom_tool_call_input.delta" in names
    assert "response.custom_tool_call_input.done" in names
    added = next(data for name, data in events if name == "response.output_item.added")
    assert added["item"]["type"] == "custom_tool_call"
    done = next(data for name, data in events if name == "response.output_item.done")
    assert done["item"]["input"] == "*** Begin Patch\n*** End Patch"


def test_text_format_adds_json_instruction() -> None:
    payload = responses_routes.to_chat_request(
        {
            "model": "m",
            "input": "输出 JSON",
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "x",
                    "schema": {
                        "type": "object",
                        "properties": {"a": {"type": "string"}},
                    },
                }
            },
        }
    )
    assert payload["messages"][0]["role"] == "system"
    assert "JSON Schema" in payload["messages"][0]["content"]
    assert payload["messages"][1] == {"role": "user", "content": "输出 JSON"}


def test_usage_reports_reasoning_and_parallel_echo() -> None:
    encoder = responses_routes.ResponsesStreamEncoder(
        "m", parallel_tool_calls=False
    )
    encoder.start()
    encoder.feed({"choices": [{"delta": {"content": "hi"}}]})
    encoder.feed(
        {
            "usage": {
                "prompt_tokens": 3,
                "completion_tokens": 4,
                "completion_tokens_details": {"reasoning_tokens": 2},
            }
        }
    )
    chunks = encoder.finish()
    completed = parse_stream("".join(chunks))[-1][1]["response"]
    assert completed["parallel_tool_calls"] is False
    assert completed["usage"]["output_tokens_details"]["reasoning_tokens"] == 2


def test_responses_truncates_at_max_output_tokens() -> None:
    encoder = responses_routes.ResponsesStreamEncoder("m", max_output_tokens=2)
    encoder.start()
    assert encoder.feed({"choices": [{"delta": {"content": "abcd"}}]})
    assert encoder.feed({"choices": [{"delta": {"content": "efgh"}}]})
    # 达到上限后不再下发内容
    assert encoder.feed({"choices": [{"delta": {"content": "ijkl"}}]}) == []
    chunks = encoder.finish()
    completed = parse_stream("".join(chunks))[-1][1]["response"]
    assert completed["status"] == "incomplete"
    assert completed["incomplete_details"] == {"reason": "max_output_tokens"}


def test_responses_retrieve_endpoint(config) -> None:
    app, client = make_client(config, text_content())
    with client:
        prepare(app)
        created = client.post(
            "/v1/responses",
            headers=headers(),
            json={"model": "ide-test-model", "input": "你好"},
        )
        assert created.status_code == 200, created.text
        response_id = created.json()["id"]
        fetched = client.get(f"/v1/responses/{response_id}", headers=headers())
        assert fetched.status_code == 200
        assert fetched.json()["id"] == response_id
        missing = client.get("/v1/responses/resp_missing", headers=headers())
        assert missing.status_code == 404
        assert missing.json()["error"]["type"] == "not_found_error"


def test_responses_stream_first_token_error_returns_http_status(config) -> None:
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
            "/v1/responses",
            headers=headers(),
            json={
                "model": "ide-test-model",
                "input": "hi",
                "stream": True,
            },
        )
        # 首字前的错误要落在 HTTP 状态上，客户端才能按官方语义重试
        assert response.status_code == 400
        assert response.json()["error"]["type"] == "invalid_request_error"


def test_responses_records_own_endpoint(config) -> None:
    app, client = make_client(config, text_content())
    with client:
        prepare(app)
        response = client.post(
            "/v1/responses",
            headers=headers(),
            json={"model": "ide-test-model", "input": "你好"},
        )
        assert response.status_code == 200, response.text
        with app.state.accounts.db.read() as conn:
            row = conn.execute(
                "SELECT endpoint FROM usage_events ORDER BY id DESC LIMIT 1"
            ).fetchone()
        assert row["endpoint"] == "/v1/responses"


def test_responses_forwards_upstream_headers(config) -> None:
    app, client = make_client(config, text_content())
    with client:
        prepare(app)
        response = client.post(
            "/v1/responses",
            headers=headers(),
            json={"model": "ide-test-model", "input": "你好"},
        )
        assert response.status_code == 200, response.text
        # 排障头不能因为翻译层而丢掉（非流式只带 X-Request-Id）
        assert response.headers.get("x-request-id")
