from __future__ import annotations

import base64
import json
import time

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi.testclient import TestClient

from app.accounts.models import build_device
from app.main import create_app
from app.upstream import ide_upload, native_agent
from tests.conftest import make_jwt


def sse(*events: tuple[str, dict]) -> bytes:
    out: list[str] = []
    for name, data in events:
        out.append(f"event: {name}")
        out.append("data: " + json.dumps(data, ensure_ascii=False))
        out.append("")
    return ("\n".join(out) + "\n").encode("utf-8")


def decrypt_body(content: bytes, headers: httpx.Headers) -> dict:
    raw = base64.b64decode(content)
    key = bytearray(native_agent.master_key())
    pin = bytes.fromhex(headers["x-request-pin"])
    for index in range(8):
        key[index] ^= pin[index]
    plain = AESGCM(bytes(key)).decrypt(
        raw[:12], raw[12:], headers["x-requested-at"].encode()
    )
    return json.loads(plain)


def prepare_account(app) -> None:
    store = app.state.accounts
    token = make_jwt({"data": {"id": "user-1"}, "exp": 4102444800})
    store.add_manual(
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


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "查询城市天气",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    }
]


def make_app(
    config,
    native_events=None,
    native_status=200,
    raw_events=None,
    seen=None,
    upload_ok=False,
    upload_fail_times=0,
    commit_events=None,
    commit_queue=None,
    commit_status=200,
    create_queue=None,
    query_response=None,
):
    seen = seen if seen is not None else []
    config.api_key = "test-key"
    config.native_tools = True
    config.native_interval = 0
    # 默认不重试：重试用例自己设次数，其余用例不必为空等退避
    config.native_retries = 0
    # 账单基线查询不应打到真实上游
    config.usage_api_host = "http://127.0.0.1:9"
    # upload_fail_times>0 时前几次上传按失败返回，用来验证上传重试
    upload_failures_left = [upload_fail_times]

    def upload_down() -> bool:
        if upload_failures_left[0] > 0:
            upload_failures_left[0] -= 1
            return True
        return not upload_ok

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/api/agent/v3/query_history_state"):
            seen.append(("query", decrypt_body(request.content, request.headers)))
            return httpx.Response(
                200, json=query_response if query_response is not None else {
                    "missing": None, "code": None, "message": None
                }
            )
        if path.endswith("/api/agent/v3/sync_history_state"):
            seen.append(("sync", decrypt_body(request.content, request.headers)))
            return httpx.Response(
                200, json={"code": None, "message": "success"}
            )
        if path.endswith("/api/ide/v1/get_resource_upload_url"):
            # 只有这一步消耗失败次数：一次上传失败 = 这一整个序列失败
            if upload_down():
                return httpx.Response(500, text="upload disabled")
            seen.append(("upload_url", json.loads(request.content)))
            return httpx.Response(
                200,
                json={
                    "session_key": "session-1",
                    "upload_hosts": ["upload.test"],
                    "store_infos": [
                        {"store_uri": "tos/x/image/a_1x1.trae", "auth": "auth-1"}
                    ],
                },
            )
        if request.url.host == "upload.test":
            if not upload_ok:
                return httpx.Response(500, text="upload disabled")
            seen.append(("upload_put", {"bytes": len(request.content)}))
            return httpx.Response(200, json={"success": 0})
        if path.endswith("/api/ide/v1/commit_resource_upload_result"):
            if not upload_ok:
                return httpx.Response(500, text="upload disabled")
            seen.append(("upload_commit", json.loads(request.content)))
            return httpx.Response(200, json={})
        if path.endswith("/api/agent/v3/create_agent_task"):
            seen.append(("create", decrypt_body(request.content, request.headers)))
            if native_status != 200:
                return httpx.Response(native_status, text="native unavailable")
            events = create_queue.pop(0) if create_queue else (native_events or [])
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse(*events),
            )
        if path.endswith("/api/agent/v3/commit_toolcall_result"):
            seen.append(("commit", decrypt_body(request.content, request.headers)))
            if native_status != 200 or commit_status != 200:
                return httpx.Response(
                    commit_status if native_status == 200 else native_status,
                    text="native unavailable",
                )
            if commit_queue:
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=sse(*commit_queue.pop(0)),
                )
            if commit_events is not None:
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=sse(*commit_events),
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse(
                    (
                        "thought",
                        {
                            "thought": "北京晴",
                            "reasoning_content": "",
                        },
                    ),
                    ("turn_completion", {"task_completion": True}),
                ),
            )
        if path.endswith("/llm_raw_chat"):
            seen.append(("raw", json.loads(request.content)))
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse(
                    *(
                        raw_events
                        or [
                            ("text_delta", {"delta": "fallback answer"}),
                            ("done", {"finish_reason": "stop"}),
                        ]
                    )
                ),
            )
        return httpx.Response(500, text="unexpected " + path)

    app = create_app(config, transport=httpx.MockTransport(handler))
    return app, TestClient(app)


CREATE_EVENTS = [
    ("agent_identity", {"agent_type": "solo_agent"}),
    (
        "task_created",
        {"task_id": "task-1", "agent_run_id": "run-1"},
    ),
    ("thought", {"thought": "查一下", "reasoning_content": ""}),
    (
        "tool_call",
        {
            "toolcall_id": "call_1",
            "tool_name": "mcp_local_get_weather",
            "arguments": "{}",
        },
    ),
    (
        "tool_call",
        {
            "toolcall_id": "call_1",
            "tool_name": "mcp_local_get_weather",
            "arguments": '{"city":"北京"}',
        },
    ),
    ("token_usage", {"usage": {"prompt_tokens": 12, "completion_tokens": 3}}),
    ("turn_completion", {"task_completion": True}),
]


def test_native_tool_call_and_commit_roundtrip(config) -> None:
    seen: list[tuple[str, dict]] = []
    app, client = make_app(config, CREATE_EVENTS, seen=seen)
    with client:
        prepare_account(app)
        first = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "北京天气"}],
                "tools": TOOLS,
            },
        )
        assert first.status_code == 200, first.text
        body = first.json()
        call = body["choices"][0]["message"]["tool_calls"][0]
        assert call["id"] == "call_1"
        assert call["function"]["name"] == "get_weather"
        assert json.loads(call["function"]["arguments"]) == {"city": "北京"}
        assert body["choices"][0]["finish_reason"] == "tool_calls"
        assert body["trae"]["transport"] == "native"

        create = next(payload for kind, payload in seen if kind == "create")
        assert create["mcp_tool_list"][0]["server_name"] == "local"
        assert create["mcp_tool_name"] == {"local": ["get_weather"]}
        entry = create["mcp_tool_list"][0]["tools"][0]
        assert entry["name"] == "get_weather"
        assert json.loads(entry["input_schema"])["properties"]["city"]

        second = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [
                    {"role": "user", "content": "北京天气"},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"北京"}',
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_1",
                        "content": "晴 25 度",
                    },
                ],
                "tools": TOOLS,
            },
        )
        assert second.status_code == 200, second.text
        assert second.json()["choices"][0]["message"]["content"] == "北京晴"
        commit = next(payload for kind, payload in seen if kind == "commit")
        result = commit["toolcall_results"][0]
        assert result["toolcall_id"] == "call_1"
        assert result["toolcall_name"] == "mcp_local_get_weather"
        assert result["agent_run_id"] == "run-1"
        assert json.loads(result["toolcall_resp"])["content"][0]["text"] == "晴 25 度"

        with app.state.accounts.db.read() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM native_sessions").fetchone()
        assert row["n"] == 0


def test_native_followup_instruction_rebuilds_instead_of_commit(config) -> None:
    seen: list[tuple[str, dict]] = []
    app, client = make_app(config, CREATE_EVENTS, seen=seen)
    with client:
        prepare_account(app)
        first = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "北京天气"}],
                "tools": TOOLS,
            },
        )
        assert first.status_code == 200, first.text

        second = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [
                    {"role": "user", "content": "北京天气"},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"北京"}',
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_1",
                        "content": "晴 25 度",
                    },
                    {"role": "user", "content": "顺便看看上海"},
                ],
                "tools": TOOLS,
            },
        )
        assert second.status_code == 200, second.text
        kinds = [kind for kind, _payload in seen]
        # commit 只能回灌工具结果；带新指令的请求必须重开任务，不能丢指令
        assert "commit" not in kinds
        creates = [payload for kind, payload in seen if kind == "create"]
        assert len(creates) == 2
        prompt = creates[-1]["user_input"]["messages"][0]["text_content"]
        assert "晴 25 度" in prompt
        assert "顺便看看上海" in prompt


def test_has_followup_instruction() -> None:
    session = native_agent.NativeSession(
        conversation_key="k",
        conversation_id="c",
        task_id="t",
        pending=[
            {"id": "call_9", "name": "mcp_local_get_weather", "arguments": "{}"}
        ],
    )
    base = [
        {"role": "user", "content": "北京天气"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_9",
                    "function": {"name": "get_weather", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_9", "content": "晴"},
    ]
    assert native_agent.has_followup_instruction(session, base) is False
    assert native_agent.has_followup_instruction(
        session, base + [{"role": "user", "content": "顺便看看上海"}]
    ) is True
    # 空白追加消息不算新指令
    assert native_agent.has_followup_instruction(
        session, base + [{"role": "user", "content": "   "}]
    ) is False
    # 只带图片的追加消息也要重建，否则 commit 会把它丢掉
    assert native_agent.has_followup_instruction(
        session,
        base
        + [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,AAA"},
                    }
                ],
            }
        ],
    ) is True
    assert native_agent.has_followup_instruction(None, base) is False


def test_render_messages_truncates_on_block_boundaries() -> None:
    messages = [
        {"role": "user", "content": "第一段" * 50},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "function": {"name": "get_weather", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "工具结果" * 200},
        {"role": "user", "content": "最后一问"},
    ]
    text = native_agent.render_messages(messages, limit=600)
    # 放不下的块裁成头尾两段并写明省略量，不再整块丢弃：整块丢会让
    # 上下文只剩几千字符，模型只看得见残余的工具结果。
    assert "...[history truncated]..." in text
    assert "第一段" in text
    assert "最后一问" in text
    assert "[omitted" in text
    assert len(text) <= 600


def test_render_messages_keeps_context_when_tool_result_exceeds_budget() -> None:
    messages = [
        {"role": "user", "content": "任务原文：只读梅理网关"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "工具输出" * 700_000},
        {"role": "user", "content": "继续"},
    ]
    stats: dict = {}
    text = native_agent.render_messages(messages, 1_194_000, stats=stats)
    # 单个工具结果就超过整个预算时，其余内容仍要保住，结果接近预算
    assert "任务原文" in text
    assert "继续" in text
    assert len(text) > 1_000_000
    assert stats["clipped_blocks"] >= 1


def test_render_messages_clips_oversized_text_block() -> None:
    messages = [
        {"role": "user", "content": "开头" * 10},
        {"role": "user", "content": "巨块" * 200_000},
        {"role": "user", "content": "最后一问"},
    ]
    text = native_agent.render_messages(messages, limit=200_000)
    # 超大文本块按剩余预算裁一段，不能整块丢掉；结果总体仍不超预算很多
    assert "最后一问" in text
    assert "开头" in text
    assert len(text) > 100_000
    assert len(text) < 220_000


def test_native_create_keeps_task_text_when_tool_result_overflows(config) -> None:
    """单个工具结果超过整段预算时，任务原文不能跟着一起被裁没。"""

    seen: list[tuple[str, dict]] = []
    app, client = make_app(config, CREATE_EVENTS, seen=seen)
    task = "任务原文暗号 Q7X：只读梅理网关的请求体处理。"
    with client:
        prepare_account(app)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [
                    {"role": "user", "content": task},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": "{}",
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_1",
                        "content": "工具输出" * 300_000,
                    },
                    {"role": "user", "content": "继续，并复述暗号"},
                ],
                "tools": TOOLS,
            },
        )
        assert response.status_code == 200, response.text
        create = payloads(seen, "create")[0]
        prompt = create["user_input"]["messages"][0]["text_content"]
        # 之前整块丢弃时这里只剩几千字符，模型只能对着残余工具结果回答
        assert "Q7X" in prompt
        assert "复述暗号" in prompt
        # 测试模型输入上限 = 100k − 64k 输出预留，再乘原生通道 87.5%
        assert len(prompt) > 40_000


def test_native_prompt_keeps_task_when_tool_result_exceeds_budget(config) -> None:
    """单个工具结果超过预算时，发往上游的 prompt 仍要保住任务原文。"""

    seen: list[tuple[str, dict]] = []
    app, client = make_app(config, CREATE_EVENTS, seen=seen)
    messages = [
        {"role": "user", "content": "任务原文暗号 Q7X：读梅理网关。"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_9",
                    "function": {"name": "get_weather", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_9", "content": "工具输出" * 200_000},
        {"role": "user", "content": "继续，复述暗号。"},
    ]
    with client:
        prepare_account(app)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={"model": "ide-test-model", "messages": messages, "tools": TOOLS},
        )
        assert response.status_code == 200, response.text
        create = next(payload for kind, payload in seen if kind == "create")
        text = create["user_input"]["messages"][0]["text_content"]
        # 只丢工具结果会让 prompt 只剩几千字符；现在应接近上下文预算
        assert "Q7X" in text
        assert "复述暗号" in text
        # 测试模型输入上限 = 100k − 64k 输出预留，再乘原生通道 87.5%
        assert len(text) > 40_000


def test_native_falls_back_to_text_channel(config) -> None:
    app, client = make_app(config, native_status=404)
    with client:
        prepare_account(app)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "你好"}],
                "tools": TOOLS,
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["choices"][0]["message"]["content"] == "fallback answer"
        assert body["trae"]["transport"] == "raw"
        with app.state.accounts.db.read() as conn:
            count = conn.execute("SELECT COUNT(*) AS n FROM native_sessions").fetchone()
        assert count["n"] == 0


def test_build_create_body_attaches_image_ids(config) -> None:
    body = native_agent.build_create_body(
        {"config_name": "test-model", "config_source": 1},
        config,
        build_device(),
        conversation_id="conv-1",
        prompt="看图",
        entries=[],
        image_ids=["tos/a.trae", ""],
    )
    assert body["user_input"]["messages"] == [
        {"type": "text", "text_content": "看图"},
        {"type": "image", "image_id": "tos/a.trae"},
    ]


def test_render_messages_inlines_attachment_text() -> None:
    body = base64.b64encode("NATIVE-ATTACH-MARKER".encode("utf-8")).decode("ascii")
    text = native_agent.render_messages(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "读这个文件"},
                    {
                        "type": "file",
                        "file": {
                            "filename": "a.txt",
                            "file_data": "data:text/plain;base64," + body,
                        },
                    },
                ],
            }
        ]
    )
    assert "读这个文件" in text
    # 附件正文要真的进 prompt，否则模型会以为没收到
    assert "NATIVE-ATTACH-MARKER" in text
    assert "base64" not in text


def test_build_create_body_ignores_attachments(config) -> None:
    # 附件没有可用的引用字段，不能写进 query 假装支持
    body = native_agent.build_create_body(
        {"config_name": "test-model", "config_source": 1},
        config,
        build_device(),
        conversation_id="conv-1",
        prompt="读文件",
        entries=[],
    )
    query = json.loads(body["user_input"]["query"])
    assert query == [{"type": "text", "data": {"content": "读文件"}}]


def test_render_messages_skips_image_placeholder() -> None:
    text = native_agent.render_messages(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "描述这张图"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,AAA"},
                    },
                ],
            }
        ]
    )
    assert "描述这张图" in text
    assert "omitted" not in text


def test_render_messages_drops_all_images_from_text() -> None:
    text = native_agent.render_messages(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "第一轮"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
                ],
            },
            {"role": "assistant", "content": "红色"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "第三轮"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,BBB"}},
                ],
            },
        ]
    )
    # 历史轮的图片只留引用；最后一轮的图片随任务附带，不进正文
    assert "第一轮" in text and "第三轮" in text
    assert text.count("[历史图片（已省略）]") == 1
    assert "[说明]" not in text
    assert "base64" not in text


def test_last_user_image_only_considers_tail_user_block() -> None:
    image_content = [
        {"type": "text", "text": "看图"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
    ]
    # 图文拆成尾部两条用户消息：仍取带图那条
    index, content = native_agent.last_user_image(
        [
            {"role": "user", "content": image_content},
            {"role": "user", "content": [{"type": "text", "text": "追问"}]},
        ]
    )
    assert index == 0
    assert content == image_content
    # 中间隔了一轮回答：旧图属于历史，不再当本轮附件
    index, content = native_agent.last_user_image(
        [
            {"role": "user", "content": image_content},
            {"role": "assistant", "content": "收到"},
            {"role": "user", "content": [{"type": "text", "text": "追问"}]},
        ]
    )
    assert (index, content) == (-1, None)


def test_tool_image_urls_only_current_round() -> None:
    old = {"type": "image_url", "image_url": {"url": "data:image/png;base64,OLD"}}
    new = {"type": "image_url", "image_url": {"url": "data:image/png;base64,NEW"}}
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "screenshot", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": [{"type": "text", "text": "旧截图"}, old],
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_2",
                    "type": "function",
                    "function": {"name": "screenshot", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_2",
            "content": [{"type": "text", "text": "新截图"}, new],
        },
    ]
    assert native_agent.tool_image_urls(messages) == ["data:image/png;base64,NEW"]
    marked = native_agent.mark_tool_images(
        messages, {"data:image/png;base64,NEW": "tos/new.trae"}
    )
    # 历史工具图原样保留，只有本轮换成引用文字
    assert marked[1]["content"][1]["type"] == "image_url"
    assert marked[3]["content"][1]["text"] == (
        "[工具结果图片 #1，已作为本轮附件]"
    )


def test_native_does_not_attach_old_image_after_reply(config) -> None:
    # 中间隔了一轮回答的旧图属于历史，不能当成本轮附件重新上传
    seen: list[tuple[str, dict]] = []
    app, client = make_app(config, CREATE_EVENTS, seen=seen, upload_ok=True)
    ide_upload.clear_cache()
    with client:
        prepare_account(app)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "看这张图"},
                            {
                                "type": "image_url",
                                "image_url": "data:image/png;base64,QUJD",
                            },
                        ],
                    },
                    {"role": "assistant", "content": "红色"},
                    {"role": "user", "content": "图里是什么"},
                ],
                "tools": TOOLS,
            },
        )
        assert response.status_code == 200, response.text
        assert [kind for kind, _ in seen if kind == "upload_url"] == []
        create = next(payload for kind, payload in seen if kind == "create")
        parts = create["user_input"]["messages"]
        assert not [part for part in parts if part.get("type") == "image"]


def test_render_messages_skips_attached_image_message() -> None:
    text = native_agent.render_messages(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "看这张图"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
                ],
            },
            {"role": "user", "content": [{"type": "text", "text": "这是什么"}]},
        ],
        attached_image_index=0,
    )
    assert "看这张图" in text and "这是什么" in text
    assert "[历史图片" not in text
    assert "base64" not in text


def test_native_uses_uploaded_image_reference(config) -> None:
    seen: list[tuple[str, dict]] = []
    app, client = make_app(config, CREATE_EVENTS, seen=seen, upload_ok=True)
    ide_upload.clear_cache()
    with client:
        prepare_account(app)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "这是什么颜色"},
                            {
                                "type": "image_url",
                                "image_url": "data:image/png;base64,QUJD",
                            },
                        ],
                    }
                ],
                "tools": TOOLS,
            },
        )
        assert response.status_code == 200, response.text
        kinds = [kind for kind, _ in seen]
        assert "upload_url" in kinds and "upload_put" in kinds
        create = next(payload for kind, payload in seen if kind == "create")
        parts = create["user_input"]["messages"]
        assert parts[0]["type"] == "text"
        assert {"type": "image", "image_id": "tos/x/image/a_1x1.trae"} in parts
        # 图片单独引用后，正文不再出现占位说明
        assert "image omitted" not in parts[0]["text_content"]
        assert response.json()["trae"]["transport"] == "native"


def test_native_uploads_only_current_turn_images(config) -> None:
    seen: list[tuple[str, dict]] = []
    app, client = make_app(config, CREATE_EVENTS, seen=seen, upload_ok=True)
    ide_upload.clear_cache()
    with client:
        prepare_account(app)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "第一轮"},
                            {
                                "type": "image_url",
                                "image_url": "data:image/png;base64,QUJD",
                            },
                        ],
                    },
                    {"role": "assistant", "content": "红色"},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "这一轮发了几张图"},
                            {
                                "type": "image_url",
                                "image_url": "data:image/png;base64,REVG",
                            },
                        ],
                    },
                ],
                "tools": TOOLS,
            },
        )
        assert response.status_code == 200, response.text
        # 只上传最后一条用户消息里的图片
        uploads = [payload for kind, payload in seen if kind == "upload_url"]
        assert len(uploads) == 1
        create = next(payload for kind, payload in seen if kind == "create")
        parts = create["user_input"]["messages"]
        assert len([part for part in parts if part.get("type") == "image"]) == 1
        # 历史图片不进入请求，正文里只留引用占位
        assert "[历史图片（已省略）]" in parts[0]["text_content"]
        assert "base64" not in parts[0]["text_content"]


def test_native_attaches_previous_user_message_image(config) -> None:
    # 图文拆成两条用户消息时，图片属于最近一条带图消息，仍要作为本轮附件
    seen: list[tuple[str, dict]] = []
    app, client = make_app(config, CREATE_EVENTS, seen=seen, upload_ok=True)
    ide_upload.clear_cache()
    with client:
        prepare_account(app)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "看这张图"},
                            {
                                "type": "image_url",
                                "image_url": "data:image/png;base64,QUJD",
                            },
                        ],
                    },
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": "图片里是什么"}],
                    },
                ],
                "tools": TOOLS,
            },
        )
        assert response.status_code == 200, response.text
        uploads = [payload for kind, payload in seen if kind == "upload_url"]
        assert len(uploads) == 1
        create = next(payload for kind, payload in seen if kind == "create")
        parts = create["user_input"]["messages"]
        assert len([part for part in parts if part.get("type") == "image"]) == 1
        # 附件单独提交，正文不再说图片已省略
        assert "[历史图片" not in parts[0]["text_content"]
        assert "看这张图" in parts[0]["text_content"]
        assert "图片里是什么" in parts[0]["text_content"]


def test_native_replays_tool_result_images(config) -> None:
    # 会话状态丢失后的无状态重放：工具结果里的图片不能只留文字
    seen: list[tuple[str, dict]] = []
    app, client = make_app(config, CREATE_EVENTS, seen=seen, upload_ok=True)
    ide_upload.clear_cache()
    with client:
        prepare_account(app)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [
                    {"role": "user", "content": "截个图"},
                    {
                        "role": "assistant",
                        "content": "",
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
                    {
                        "role": "tool",
                        "tool_call_id": "call_1",
                        "name": "get_weather",
                        "content": [
                            {"type": "text", "text": "截图完成"},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": "data:image/png;base64,QUJD"
                                },
                            },
                        ],
                    },
                    {"role": "user", "content": "图片里是什么"},
                ],
                "tools": TOOLS,
            },
        )
        assert response.status_code == 200, response.text
        # 工具结果里的图片要上传并作为本轮附件提交
        uploads = [payload for kind, payload in seen if kind == "upload_url"]
        assert len(uploads) == 1
        create = next(payload for kind, payload in seen if kind == "create")
        parts = create["user_input"]["messages"]
        assert len([part for part in parts if part.get("type") == "image"]) == 1
        # 正文只留引用文字，不带 base64
        assert "[工具结果图片 #1" in parts[0]["text_content"]
        assert "base64" not in parts[0]["text_content"]


def test_tool_image_urls_dedupes_and_skips_user_messages() -> None:
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}
    tool = {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": [{"type": "text", "text": "结果"}, image],
    }
    user = {
        "role": "user",
        "content": [{"type": "text", "text": "看图"}, image],
    }
    assert native_agent.tool_image_urls([user, tool, tool]) == [
        "data:image/png;base64,AAA"
    ]


def test_mark_tool_images_replaces_blocks() -> None:
    tool = {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": [
            {"type": "text", "text": "结果"},
            {
                "type": "image_url",
                "image_url": {"url": "data:image/png;base64,AAA"},
            },
            {
                "type": "image_url",
                "image_url": {"url": "data:image/png;base64,BBB"},
            },
        ],
    }
    marked = native_agent.mark_tool_images(
        [tool],
        {
            "data:image/png;base64,AAA": "tos/a.trae",
            "data:image/png;base64,BBB": "",
        },
    )
    types = [part["type"] for part in marked[0]["content"]]
    assert types == ["text", "text", "text"]
    assert marked[0]["content"][1]["text"] == "[工具结果图片 #1，已作为本轮附件]"
    assert marked[0]["content"][2]["text"] == "[工具结果图片，加载失败]"
    # 不改原消息
    assert tool["content"][1]["type"] == "image_url"


def test_native_uploads_multiple_images_in_one_turn(config) -> None:
    seen: list[tuple[str, dict]] = []
    app, client = make_app(config, CREATE_EVENTS, seen=seen, upload_ok=True)
    ide_upload.clear_cache()
    with client:
        prepare_account(app)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "对比这两张图"},
                            {"type": "image_url", "image_url": "data:image/png;base64,QUJD"},
                            {"type": "image_url", "image_url": "data:image/png;base64,REVG"},
                        ],
                    }
                ],
                "tools": TOOLS,
            },
        )
        assert response.status_code == 200, response.text
        # 本轮两张图并发上传，都要进入任务（返回顺序按 urls 保持）
        uploads = [payload for kind, payload in seen if kind == "upload_url"]
        assert len(uploads) == 2
        create = next(payload for kind, payload in seen if kind == "create")
        parts = create["user_input"]["messages"]
        assert len([part for part in parts if part.get("type") == "image"]) == 2
        assert response.json()["trae"]["transport"] == "native"


def test_image_request_falls_back_when_upload_fails(config) -> None:
    seen: list[tuple[str, dict]] = []
    app, client = make_app(config, CREATE_EVENTS, seen=seen)
    ide_upload.clear_cache()
    with client:
        prepare_account(app)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "这是什么颜色"},
                            {"type": "image_url", "image_url": "data:image/png;base64,AAA"},
                        ],
                    }
                ],
                "tools": TOOLS,
            },
        )
        assert response.status_code == 200, response.text
        kinds = [kind for kind, _ in seen]
        # 上传不可用时不进原生通道，改走 IDE 通道直传图片
        assert "create" not in kinds
        raw = next(payload for kind, payload in seen if kind == "raw")
        images = [
            block
            for block in raw["messages"][-1]["content"]
            if block.get("type") == "image_url"
        ]
        assert images == [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}
        ]
        assert response.json()["trae"]["transport"] == "raw"


def test_native_image_upload_retries_before_falling_back(config, monkeypatch) -> None:
    """上传抖动按 native_retries 重试，重试成功后仍走原生通道。"""

    monkeypatch.setattr(native_agent, "_retry_delay", lambda attempt: 0.0)
    seen: list[tuple[str, dict]] = []
    app, client = make_app(
        config,
        CREATE_EVENTS,
        seen=seen,
        upload_ok=True,
        upload_fail_times=1,
    )
    config.native_retries = 1
    ide_upload.clear_cache()
    with client:
        prepare_account(app)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "这是什么颜色"},
                            {
                                "type": "image_url",
                                "image_url": "data:image/png;base64,QUJD",
                            },
                        ],
                    }
                ],
                "tools": TOOLS,
            },
        )
        assert response.status_code == 200, response.text
        kinds = [kind for kind, _ in seen]
        # 第一次上传失败，重试成功：仍然走原生通道，不退回文本桥
        assert kinds.count("upload_url") == 1
        assert "create" in kinds
        assert response.json()["trae"]["transport"] == "native"


def test_native_stream_translates_tool_calls(config) -> None:
    app, client = make_app(config, CREATE_EVENTS)
    with client:
        prepare_account(app)
        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "北京天气"}],
                "tools": TOOLS,
                "stream": True,
            },
        ) as response:
            assert response.status_code == 200
            text = "".join(response.iter_text())
        chunks = [
            json.loads(line[6:])
            for line in text.splitlines()
            if line.startswith("data: ") and line[6:] != "[DONE]"
        ]
        tool_chunks = [
            chunk
            for chunk in chunks
            if chunk.get("choices", [{}])[0].get("delta", {}).get("tool_calls")
        ]
        assert tool_chunks
        # 调用头带名称，之后的增量只补参数
        head = tool_chunks[0]["choices"][0]["delta"]["tool_calls"][0]
        assert head["function"]["name"] == "get_weather"
        function = tool_chunks[-1]["choices"][0]["delta"]["tool_calls"][0]["function"]
        assert json.loads(function["arguments"]) == {"city": "北京"}
        assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"


def test_tool_payload_sanitizes_and_maps_back() -> None:
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get weather!",
                "description": "天气",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]
    entries, back = native_agent.tool_payload(tools)
    assert entries[0]["name"] == "get_weather"
    assert back == {"mcp_local_get_weather": "get weather!"}

    entries, _back = native_agent.tool_payload(
        tools, {"type": "function", "function": {"name": "other"}}
    )
    assert entries == []


def test_render_messages_and_pending_match() -> None:
    text = native_agent.render_messages(
        [
            {"role": "system", "content": "你是助手"},
            {"role": "user", "content": "查天气"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_9",
                        "function": {"name": "get_weather", "arguments": '{"city":"北京"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_9", "content": "晴"},
        ]
    )
    assert "[system]\n你是助手" in text
    # 历史工具结果要标成已执行，避免无状态重放时模型重复发起同一调用
    assert "[tool result for call_9 | the client already executed" in text
    assert "must not be re-run]\n晴" in text

    session = native_agent.NativeSession(
        conversation_key="k",
        conversation_id="c",
        task_id="t",
        agent_run_id="r",
        pending=[
            {"id": "call_9", "name": "mcp_local_get_weather", "arguments": "{}"}
        ],
    )
    matched, contents = native_agent.pending_for_messages(
        session,
        [
            {"role": "tool", "tool_call_id": "call_9", "content": "晴"},
        ],
    )
    assert matched[0]["agent_run_id"] == "r"
    assert contents == {"call_9": "晴"}


def test_encrypt_body_roundtrip() -> None:
    import os

    pin = os.urandom(8)
    at = int(time.time())
    encrypted = native_agent.encrypt_body(b'{"a":1}', pin=pin, at=at)
    raw = base64.b64decode(encrypted)
    key = bytearray(native_agent.master_key())
    for index in range(8):
        key[index] ^= pin[index]
    plain = AESGCM(bytes(key)).decrypt(raw[:12], raw[12:], str(at).encode())
    assert json.loads(plain) == {"a": 1}


def test_run_mcp_alias_maps_to_client_tool() -> None:
    name, arguments = native_agent.client_call(
        "run_mcp",
        '{"args":{"city":"北京"},"server_name":"local","tool_name":"get_weather"}',
        {"mcp_local_get_weather": "get_weather"},
    )
    assert name == "get_weather"
    assert json.loads(arguments) == {"city": "北京"}


def test_merge_fragment_handles_snapshot_and_incremental() -> None:
    # 上游多数时候发累计快照（"{}" → 完整参数），偶尔发真增量
    assert native_agent._merge_fragment("", '{"city":"北京"}') == '{"city":"北京"}'
    assert native_agent._merge_fragment("{}", '{"city":"北京"}') == '{"city":"北京"}'
    assert native_agent._merge_fragment('{"city":', '"北京"}') == '{"city":"北京"}'
    # 旧快照晚到不能把更完整的参数覆盖回去
    assert native_agent._merge_fragment('{"city":"北京"}', '{"city":') == '{"city":"北京"}'


def test_adapt_emits_call_header_before_completion() -> None:
    import asyncio

    async def events():
        yield {
            "event": "tool_call",
            "data": {
                "toolcall_id": "call_1",
                "tool_name": "mcp_local_get_weather",
                "arguments": "{}",
            },
        }
        yield {
            "event": "tool_call",
            "data": {
                "toolcall_id": "call_1",
                "tool_name": "mcp_local_get_weather",
                "arguments": '{"city":"北京"}',
            },
        }
        yield {"event": "turn_completion", "data": {}}

    async def consume():
        turn = native_agent.NativeTurn(conversation_id="c")
        return [
            event
            async for event in native_agent.adapt(
                events(), turn, {"mcp_local_get_weather": "get_weather"}
            )
        ]

    out = asyncio.run(consume())
    # 名称一到就发调用头，参数留到收尾整段发（快照语义不适合逐字增量）
    assert out[0] == {
        "event": "tool_call_start",
        "data": {"tool_call": {"id": "call_1", "name": "get_weather"}},
    }
    assert out[1]["event"] == "tool_call"
    assert out[1]["data"]["tool_calls"][0]["function"]["arguments"] == (
        '{"city":"北京"}'
    )
    assert out[2]["event"] == "turn_completion"


def test_adapt_opens_run_mcp_header_before_arguments_complete() -> None:
    import asyncio

    async def events():
        yield {
            "event": "tool_call",
            "data": {
                "toolcall_id": "call_run",
                "tool_name": "run_mcp",
                "arguments": (
                    '{"args":{"city":"北京"},"server_name":"local",'
                    '"tool_name":"get_weather"}'
                ),
            },
        }
        yield {"event": "turn_completion", "data": {}}

    async def consume():
        turn = native_agent.NativeTurn(conversation_id="c")
        return [
            event
            async for event in native_agent.adapt(
                events(), turn, {"mcp_local_get_weather": "get_weather"}
            )
        ]

    out = asyncio.run(consume())
    # 包裹工具的真实工具名从参数里解析出来就提前发头，不再等整轮结束
    starts = [event for event in out if event["event"] == "tool_call_start"]
    assert starts and starts[0]["data"]["tool_call"]["name"] == "get_weather"
    calls = [event for event in out if event["event"] == "tool_call"]
    assert calls
    assert calls[0]["data"]["tool_calls"][0]["function"]["name"] == "get_weather"


def test_adapt_skips_call_header_when_arguments_truncated() -> None:
    import asyncio

    async def events():
        yield {
            "event": "tool_call",
            "data": {
                "toolcall_id": "call_t",
                "tool_name": "mcp_local_get_weather",
                "arguments": '{"city":',
            },
        }
        yield {"event": "turn_completion", "data": {}}

    async def consume():
        turn = native_agent.NativeTurn(conversation_id="c")
        return [
            event
            async for event in native_agent.adapt(
                events(),
                turn,
                {"mcp_local_get_weather": "get_weather"},
                early_header=False,
            )
        ]

    out = asyncio.run(consume())
    # 关掉提前显示时，参数被截断不能开调用头：下游会丢弃这条调用，
    # 客户端只会拿到一个空参数、可执行的假调用。
    assert all(event["event"] != "tool_call_start" for event in out)
    assert any(event["event"] == "tool_call" for event in out)


def test_adapt_skips_call_header_for_non_object_arguments() -> None:
    import asyncio

    async def events():
        yield {
            "event": "tool_call",
            "data": {
                "toolcall_id": "call_a",
                "tool_name": "mcp_local_get_weather",
                "arguments": "[1,2]",
            },
        }
        yield {"event": "turn_completion", "data": {}}

    async def consume():
        turn = native_agent.NativeTurn(conversation_id="c")
        return [
            event
            async for event in native_agent.adapt(
                events(),
                turn,
                {"mcp_local_get_weather": "get_weather"},
                early_header=False,
            )
        ]

    out = asyncio.run(consume())
    # 关掉提前显示时，合法 JSON 但不是对象同样不开头
    assert all(event["event"] != "tool_call_start" for event in out)


def test_native_stream_truncated_arguments_never_sends_call(config) -> None:
    events = [
        ("task_created", {"task_id": "task-3", "agent_run_id": "run-3"}),
        (
            "tool_call",
            {
                "toolcall_id": "call_t",
                "tool_name": "mcp_local_get_weather",
                "arguments": '{"city":',
            },
        ),
        ("turn_completion", {"task_completion": True}),
    ]
    app, client = make_app(config, events)
    with client:
        prepare_account(app)
        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "北京天气"}],
                "tools": TOOLS,
                "stream": True,
            },
        ) as response:
            assert response.status_code == 200
            text = "".join(response.iter_text())
    # 参数截断：调用头先显示工具名，但这轮以错误收尾，不给可执行参数
    assert "get_weather" in text
    assert '"arguments": ""' in text
    assert "invalid arguments" in text
    assert "北京" not in text


def test_native_stream_sends_call_header_before_arguments(config) -> None:
    app, client = make_app(config, CREATE_EVENTS)
    with client:
        prepare_account(app)
        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "北京天气"}],
                "tools": TOOLS,
                "stream": True,
            },
        ) as response:
            assert response.status_code == 200
            text = "".join(response.iter_text())
    chunks = [
        json.loads(line[6:])
        for line in text.splitlines()
        if line.startswith("data: ") and line[6:] != "[DONE]"
    ]
    calls = [
        call
        for chunk in chunks
        for choice in chunk.get("choices") or []
        for call in (choice.get("delta") or {}).get("tool_calls") or []
    ]
    assert len(calls) == 2
    # 先到调用头（名称 + 空参数），再补参数；同一个 index
    assert calls[0]["id"] == "call_1"
    assert calls[0]["function"] == {"name": "get_weather", "arguments": ""}
    assert calls[0]["index"] == calls[1]["index"]
    assert "id" not in calls[1]
    assert json.loads(calls[1]["function"]["arguments"]) == {"city": "北京"}
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"


def test_native_run_mcp_stream_returns_client_tool(config) -> None:
    events = [
        ("task_created", {"task_id": "task-2", "agent_run_id": "run-2"}),
        ("thought", {"thought": "调用工具", "reasoning_content": ""}),
        (
            "tool_call",
            {
                "toolcall_id": "call_run",
                "tool_name": "run_mcp",
                "arguments": (
                    '{"args":{"city":"北京"},"server_name":"local",'
                    '"tool_name":"get_weather"}'
                ),
            },
        ),
        ("turn_completion", {"task_completion": True}),
    ]
    app, client = make_app(config, events)
    with client:
        prepare_account(app)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "北京天气"}],
                "tools": TOOLS,
            },
        )
        assert response.status_code == 200, response.text
        call = response.json()["choices"][0]["message"]["tool_calls"][0]
        assert call["function"]["name"] == "get_weather"
        assert json.loads(call["function"]["arguments"]) == {"city": "北京"}


def test_native_error_code_1005_is_not_account_fault() -> None:
    import asyncio

    from app.upstream.ide_chat import UpstreamError

    async def events():
        yield {"event": "error", "data": {"code": 1005, "message": "", "extra": '{"plan":5}'}}

    async def consume() -> None:
        turn = native_agent.NativeTurn(conversation_id="c")
        async for _event in native_agent.adapt(events(), turn, {}):
            pass

    with pytest.raises(UpstreamError) as caught:
        asyncio.run(consume())
    assert caught.value.account_fault is False
    assert "1005" in str(caught.value)


def test_gate_only_waits_when_a_request_is_in_flight(monkeypatch) -> None:
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr(native_agent.asyncio, "sleep", fake_sleep)
    native_agent._gate_last.clear()
    native_agent._gate_locks.clear()
    native_agent._gate_inflight.clear()

    import asyncio

    async def run() -> None:
        # 账号空闲：第一个请求直接放行，不等待
        assert await native_agent.gate("acct-gate", 6.0) is True
        assert not sleep_calls
        # 已有在途请求：第二个请求按间隔排队
        assert await native_agent.gate("acct-gate", 6.0) is True
        assert sleep_calls and sleep_calls[0] > 0
        # 全部结束：计数归零，下一个请求不再等待
        native_agent.gate_release("acct-gate")
        native_agent.gate_release("acct-gate")
        assert native_agent._gate_inflight == {}
        assert await native_agent.gate("acct-gate", 6.0) is True
        native_agent.gate_release("acct-gate")

    asyncio.run(run())
    assert native_agent._gate_inflight == {}

    async def zero_interval() -> None:
        # 间隔为 0 时既不等待，也不登记在途计数
        assert await native_agent.gate("acct-zero", 0) is False

    asyncio.run(zero_interval())


def test_native_retries_transient_5xx(config, monkeypatch) -> None:
    """上游 5xx 属于瞬时故障：按设置重试后再回退文本通道。"""

    monkeypatch.setattr(native_agent, "_retry_delay", lambda attempt: 0.0)
    seen: list = []
    app, client = make_app(config, native_status=500, seen=seen)
    # 重试次数要在 make_app 之后设：它会为其余用例把默认值归零
    config.native_retries = 3
    with client:
        prepare_account(app)
        response = post_chat(client, [{"role": "user", "content": "你好"}])
        assert response.status_code == 200, response.text
        assert response.json()["trae"]["transport"] == "raw"
    # 首次 + 3 次重试，每次都是完整的新请求
    assert len(payloads(seen, "create")) == 4


def test_native_retries_zero_falls_back_immediately(config, monkeypatch) -> None:
    """重试次数为 0 时一次失败就回退，不再等待。"""

    monkeypatch.setattr(native_agent, "_retry_delay", lambda attempt: 0.0)
    config.native_retries = 0
    seen: list = []
    app, client = make_app(config, native_status=500, seen=seen)
    with client:
        prepare_account(app)
        response = post_chat(client, [{"role": "user", "content": "你好"}])
        assert response.status_code == 200, response.text
        assert response.json()["trae"]["transport"] == "raw"
    assert len(payloads(seen, "create")) == 1


def test_native_route_missing_does_not_retry(config, monkeypatch) -> None:
    """路由不兼容是确定性失败，不重试，直接回退文本通道。"""

    monkeypatch.setattr(native_agent, "_retry_delay", lambda attempt: 0.0)
    config.native_retries = 3
    seen: list = []
    app, client = make_app(config, native_status=404, seen=seen)
    # 只留主地址：备用地址是同一轮里的路由回退，会让计数变成 2 次
    config.usage_api_host = ""
    with client:
        prepare_account(app)
        response = post_chat(client, [{"role": "user", "content": "你好"}])
        assert response.status_code == 200, response.text
        assert response.json()["trae"]["transport"] == "raw"
    assert len(payloads(seen, "create")) == 1


def _agent_tools(name: str = "Agent") -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "weather",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": name,
                "description": "subagent",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "description": {"type": "string"},
                        "prompt": {"type": "string"},
                        "subagent_type": {"type": "string"},
                        "response_language": {"type": "string"},
                    },
                },
            },
        },
    ]


def test_subagent_target_detects_client_agent_tool() -> None:
    tools = _agent_tools()
    _entries, back_map = native_agent.tool_payload(tools, None)
    target = native_agent.subagent_target(tools, back_map)
    assert target is not None
    assert target.name == "Agent"
    assert {"prompt", "subagent_type"} <= target.params
    weather_only = [tools[0]]
    _entries, weather_map = native_agent.tool_payload(weather_only, None)
    assert native_agent.subagent_target(weather_only, weather_map) is None


def test_adapt_maps_builtin_task_to_client_agent() -> None:
    import asyncio

    patches = [
        "{}",
        json.dumps({"description": "计算 1+"}, ensure_ascii=False),
        json.dumps({"description": "1", "query": "请"}, ensure_ascii=False),
        json.dumps({"query": "计算 1+1 的结果，只回复"}, ensure_ascii=False),
        json.dumps(
            {"query": "一个数字，不要做其他任何事情。"}, ensure_ascii=False
        ),
        json.dumps({"subagent_type": "general-purpose"}, ensure_ascii=False),
        json.dumps({"response_language": "中文"}, ensure_ascii=False),
    ]

    async def events():
        for patch in patches:
            yield {
                "event": "tool_call",
                "data": {
                    "toolcall_id": "call_task",
                    "tool_name": "Task",
                    "arguments": patch,
                },
            }
        yield {"event": "turn_completion", "data": {}}

    target = native_agent.SubagentTarget(
        name="Agent",
        params={"description", "prompt", "subagent_type", "response_language"},
    )

    async def consume():
        turn = native_agent.NativeTurn(conversation_id="c")
        out = [
            event
            async for event in native_agent.adapt(events(), turn, {}, target)
        ]
        return turn, out

    turn, out = asyncio.run(consume())
    calls = [event for event in out if event["event"] == "tool_call"]
    assert calls
    # 收尾 flush 与生成器末尾 flush 会各发一次，交给下游按 id 去重
    assert {call["data"]["tool_calls"][0]["id"] for call in calls} == {"call_task"}
    function = calls[0]["data"]["tool_calls"][0]["function"]
    assert function["name"] == "Agent"
    arguments = json.loads(function["arguments"])
    assert arguments["description"] == "计算 1+1"
    assert arguments["prompt"].startswith("请计算 1+1")
    assert arguments["prompt"].endswith("不要做其他任何事情。")
    assert arguments["subagent_type"] == "general-purpose"
    assert arguments["response_language"] == "中文"
    # 续接上游任务时仍要用上游自己的工具名
    assert turn.pending[0]["name"] == "Task"
    # 分片补丁不提前发调用头，避免客户端拿空参数执行
    assert not [event for event in out if event["event"] == "tool_call_start"]


def test_subagent_arguments_drop_async_flags() -> None:
    target = native_agent.SubagentTarget(
        name="Agent",
        params={"description", "prompt", "run_in_background", "is_async"},
    )
    arguments = json.loads(
        native_agent._subagent_arguments(
            {
                "description": "计算 1+1",
                "run_in_background": True,
                "is_async": True,
            },
            target,
        )
    )
    # 后台子代理接不住 commit 时序，统一按前台执行
    assert arguments == {"description": "计算 1+1"}


def test_builtin_subagent_pending_detects_mapped_task() -> None:
    assert native_agent.builtin_subagent_pending(
        [{"id": "call_1", "name": "Task", "patch": {"description": "x"}}]
    )
    assert not native_agent.builtin_subagent_pending(
        [{"id": "call_2", "name": "mcp_local_get_weather", "arguments": "{}"}]
    )
    assert not native_agent.builtin_subagent_pending([])


def test_prompt_rules_unchanged_without_subagent() -> None:
    assert native_agent.prompt_rules("auto", None, [{"name": "Agent"}]) == ""
    assert "必须调用" in native_agent.prompt_rules(
        "required", None, [{"name": "Agent"}]
    )


# ---------------------------------------------------------------------------
# 服务端历史续聊：会话 id 固定，下一轮只发新消息 + history_id_list


def history_event(history_id: str, source: str = "user_input") -> tuple:
    return (
        "history",
        {"history_data": {"history_id": history_id, "source": source}},
    )


WEATHER_CALL = {
    "role": "assistant",
    "content": None,
    "tool_calls": [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "get_weather", "arguments": '{"city":"北京"}'},
        }
    ],
}

WEATHER_RESULT = {"role": "tool", "tool_call_id": "call_1", "content": "晴 25 度"}

FIRST_CREATE = [
    ("agent_identity", {"agent_type": "solo_agent"}),
    ("task_created", {"task_id": "task-1", "agent_run_id": "run-1"}),
    history_event("h1"),
    ("thought", {"thought": "查一下", "reasoning_content": ""}),
    (
        "tool_call",
        {
            "toolcall_id": "call_1",
            "tool_name": "mcp_local_get_weather",
            "arguments": '{"city":"北京"}',
        },
    ),
    history_event("h2", "llm_default"),
    ("token_usage", {"usage": {"prompt_tokens": 12, "completion_tokens": 3}}),
    ("turn_completion", {"task_completion": True}),
]

TOOL_COMMIT = [
    history_event("h3", "Shell"),
    ("thought", {"thought": "北京晴", "reasoning_content": ""}),
    history_event("h4", "llm_default"),
    ("turn_completion", {"task_completion": True}),
]

SECOND_CREATE = [
    ("task_created", {"task_id": "task-2", "agent_run_id": "run-2"}),
    history_event("h5"),
    ("thought", {"thought": "上海多云", "reasoning_content": ""}),
    history_event("h6", "llm_default"),
    ("token_usage", {"usage": {"prompt_tokens": 20, "completion_tokens": 5}}),
    ("turn_completion", {"task_completion": True}),
]


def post_chat(client, messages):
    return client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer test-key"},
        json={"model": "ide-test-model", "messages": messages, "tools": TOOLS},
    )


def wait_for_seen(seen, kind: str, count: int, timeout: float = 3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if sum(1 for item, _ in seen if item == kind) >= count:
            return True
        time.sleep(0.02)
    return False


def run_weather_rounds(client, first_user_text: str = "北京天气"):
    first = post_chat(client, [{"role": "user", "content": first_user_text}])
    assert first.status_code == 200, first.text
    tool_turn = [
        {"role": "user", "content": first_user_text},
        WEATHER_CALL,
        WEATHER_RESULT,
    ]
    second = post_chat(client, tool_turn)
    assert second.status_code == 200, second.text
    assert second.json()["choices"][0]["message"]["content"] == "北京晴"
    return tool_turn + [
        {"role": "assistant", "content": "北京晴"},
        {"role": "user", "content": "上海呢"},
    ]


def payloads(seen, kind: str) -> list[dict]:
    return [payload for item, payload in seen if item == kind]


def test_incremental_tail_only_accepts_new_user_turn() -> None:
    base = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "北京天气"},
    ]
    covered = [native_agent.message_fingerprint(message) for message in base]
    followup = base + [
        {"role": "assistant", "content": "北京晴"},
        {"role": "user", "content": "上海呢"},
    ]
    # 中间夹着上一轮的最终回答：已在服务端历史里，只发新的用户消息
    assert native_agent.incremental_tail(covered, followup) == [
        {"role": "user", "content": "上海呢"}
    ]
    # assistant 正文被客户端裁剪或改写不算不一致
    trimmed = base + [
        {"role": "assistant", "content": "(已裁剪)"},
        {"role": "user", "content": "上海呢"},
    ]
    assert native_agent.incremental_tail(covered, trimmed) is not None

    # 历史被改写或压缩：整段重放
    assert native_agent.incremental_tail(
        covered, [{"role": "user", "content": "上海呢"}]
    ) is None
    edited = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "天津天气"},
        {"role": "assistant", "content": "x"},
        {"role": "user", "content": "上海呢"},
    ]
    assert native_agent.incremental_tail(covered, edited) is None

    # 末尾是工具结果轮：走 commit，不走增量
    tool_turn = base + [WEATHER_CALL, WEATHER_RESULT]
    assert native_agent.incremental_tail(covered, tool_turn) is None
    # 中间夹着还没回灌的工具调用
    assert native_agent.incremental_tail(
        covered, base + [WEATHER_CALL, {"role": "user", "content": "继续"}]
    ) is None

    # 工具结果被改写
    covered_tools = [native_agent.message_fingerprint(message) for message in tool_turn]
    rewritten = base + [
        WEATHER_CALL,
        {"role": "tool", "tool_call_id": "call_1", "content": "雨"},
        {"role": "assistant", "content": "雨"},
        {"role": "user", "content": "上海呢"},
    ]
    assert native_agent.incremental_tail(covered_tools, rewritten) is None
    # 没有覆盖记录，或没有新消息
    assert native_agent.incremental_tail([], followup) is None
    assert native_agent.incremental_tail(covered, base) is None


def test_anchor_tail_continues_after_client_compression() -> None:
    base = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "北京天气"},
        {"role": "assistant", "content": "北京晴"},
        {"role": "user", "content": "天津天气"},
        {"role": "assistant", "content": "天津阴"},
    ]
    covered = [native_agent.message_fingerprint(message) for message in base]
    # 客户端压缩：丢掉中间一轮（头尾保留），前缀对不上
    compressed = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "北京天气"},
        {"role": "user", "content": "天津天气"},
        {"role": "assistant", "content": "天津阴"},
    ]
    assert native_agent.incremental_tail(covered, compressed) is None
    # 丢消息是压缩，可以用服务端历史续接最后一条新提问
    followup = compressed + [{"role": "user", "content": "上海呢"}]
    assert native_agent.anchor_tail(covered, followup) == [
        {"role": "user", "content": "上海呢"}
    ]
    # 末尾不是用户提问：不续接
    assert native_agent.anchor_tail(covered, compressed) is None
    # 改写历史内容（不是丢消息）：服务端历史里是旧内容，必须整段重放
    edited = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "北京天气"},
        {"role": "user", "content": "天津下雨吗"},
        {"role": "assistant", "content": "天津阴"},
        {"role": "user", "content": "上海呢"},
    ]
    assert native_agent.anchor_tail(covered, edited) is None
    # 重试同一条提问：它已在历史里，不再重复发送
    assert native_agent.anchor_tail(
        covered,
        [{"role": "system", "content": "sys"}, {"role": "user", "content": "北京天气"}],
    ) is None
    # 新增了服务端历史里没有的工具结果：只能整段重放
    with_tool = followup[:-1] + [
        {"role": "tool", "tool_call_id": "call_9", "content": "结果"},
        {"role": "user", "content": "继续"},
    ]
    assert native_agent.anchor_tail(covered, with_tool) is None
    # 没有已知历史时不能凭空续接
    assert native_agent.anchor_tail([], followup) is None


def test_plan_history_turn_prefers_anchor_when_compressed() -> None:
    base = [
        {"role": "user", "content": "北京天气"},
        {"role": "assistant", "content": "北京晴"},
        {"role": "user", "content": "天津天气"},
        {"role": "assistant", "content": "天津阴"},
    ]
    state = native_agent.NativeHistory(
        conversation_key="k",
        conversation_id="c",
        account_id="a1",
        history_ids=["h1", "h2", "h3", "h4"],
        covered=[native_agent.message_fingerprint(message) for message in base],
    )
    # 客户端压缩：只丢掉中间一轮，整体顺序没变
    compressed = [
        {"role": "user", "content": "北京天气"},
        {"role": "user", "content": "天津天气"},
        {"role": "assistant", "content": "天津阴"},
        {"role": "user", "content": "上海呢"},
    ]
    plan = native_agent.plan_history_turn(state, compressed, "a1")
    assert plan.mode == "anchor"
    assert plan.conversation_id == "c"
    assert plan.history_ids == ["h1", "h2", "h3", "h4"]
    assert plan.tail == [{"role": "user", "content": "上海呢"}]


def test_plan_history_turn_requires_same_account_and_history() -> None:
    messages = [{"role": "user", "content": "一"}, {"role": "user", "content": "二"}]
    state = native_agent.NativeHistory(
        conversation_key="k",
        conversation_id="c",
        account_id="a1",
        history_ids=["h1"],
        covered=[native_agent.message_fingerprint(messages[0])],
    )
    plan = native_agent.plan_history_turn(state, messages, "a1")
    assert plan.mode == "incremental"
    assert plan.conversation_id == "c" and plan.history_ids == ["h1"]
    assert plan.tail == [{"role": "user", "content": "二"}]
    # 换了账号、没有历史 ID、没有状态：都整段重放
    assert native_agent.plan_history_turn(state, messages, "a2").mode == "replay"
    state.history_ids = []
    assert native_agent.plan_history_turn(state, messages, "a1").mode == "replay"
    assert native_agent.plan_history_turn(None, messages, "a1").mode == "replay"


def test_plan_history_turn_stops_near_history_id_limit() -> None:
    messages = [{"role": "user", "content": "一"}, {"role": "user", "content": "二"}]
    limit = native_agent.HISTORY_ID_LIMIT
    state = native_agent.NativeHistory(
        conversation_key="k",
        conversation_id="c",
        account_id="a1",
        history_ids=[f"h{i}" for i in range(limit)],
        covered=[native_agent.message_fingerprint(messages[0])],
    )
    # 上限之内照常增量续接
    assert native_agent.plan_history_turn(state, messages, "a1").mode == "incremental"
    # 接近上游的 1000 条上限：再续接只会拿到空响应，换新会话整段重放
    state.history_ids.append("h-extra")
    assert native_agent.plan_history_turn(state, messages, "a1").mode == "replay"
    assert native_agent.history_plan_reason(state, messages, "a1") == (
        "too_many_history_ids"
    )


def _turns(count: int) -> list[dict]:
    """造 count 轮问答；第一轮用说明文件开场（跨会话最容易撞的那句）。"""

    items: list[dict] = []
    for index in range(count):
        prompt = "读 .zcode-tangerine.md" if index == 0 else f"第 {index} 个问题"
        items.append({"role": "user", "content": prompt})
        items.append({"role": "assistant", "content": f"第 {index} 个回答"})
    return items


def _history(
    base: list[dict], conversation_id: str, updated_at: int
) -> native_agent.NativeHistory:
    return native_agent.NativeHistory(
        conversation_key="k",
        conversation_id=conversation_id,
        account_id="a1",
        history_ids=[f"h-{conversation_id}"],
        covered=[native_agent.message_fingerprint(message) for message in base],
        prompt_tokens=500000,
        updated_at=updated_at,
    )


def test_bridge_requires_two_matching_messages() -> None:
    """新任务与旧任务共用第一句时，不能只凭这一句桥接到旧会话。"""

    base = _turns(8)
    state = _history(base, "old", int(time.time()))
    # 新会话：第一句相同，后面的问答与历史无关
    fresh = [
        base[0],
        {"role": "assistant", "content": "收到"},
        {"role": "user", "content": "先列一下今天的计划"},
    ]
    assert native_agent.bridge_tail(state, fresh, 500) is None
    # 真是同一条会话：除第一句外还有一条用户消息能对上
    same = [
        base[0],
        base[2],
        {"role": "user", "content": "先列一下今天的计划"},
    ]
    assert native_agent.bridge_tail(state, same, 500) == same


def test_state_is_fresh_honours_ttl() -> None:
    state = _history(_turns(1), "c", 1000)
    assert native_agent.state_is_fresh(state, 0, now=10**9) is True
    assert native_agent.state_is_fresh(state, 100, now=1050) is True
    assert native_agent.state_is_fresh(state, 100, now=1200) is False
    # 没有时间戳的老记录不因升级集体失联
    legacy = _history(_turns(1), "c", 0)
    assert native_agent.state_is_fresh(legacy, 100, now=10**9) is True


def test_plan_history_multi_skips_stale_conversation() -> None:
    # 闲置超过 ttl 的会话再像也不能接
    base = _turns(8)
    messages = [
        base[0],
        base[2],
        {"role": "user", "content": "先列一下今天的计划"},
    ]
    now = int(time.time())
    stale = _history(base, "stale", now - native_agent.HISTORY_IDLE_TTL - 60)
    plan, picked = native_agent.plan_history_turn_multi(
        [stale], messages, "a1", payload_chars=500, ttl=native_agent.HISTORY_IDLE_TTL
    )
    assert plan.mode == "replay" and picked is None
    fresh = _history(base, "fresh", now)
    plan, picked = native_agent.plan_history_turn_multi(
        [fresh], messages, "a1", payload_chars=500, ttl=native_agent.HISTORY_IDLE_TTL
    )
    assert plan.mode == "anchor" and picked is not None
    assert picked.conversation_id == "fresh"


def test_plan_history_multi_prefers_recent_over_longer() -> None:
    # 两条都能接时选最近活跃的，不选历史更长的旧会话
    recent_base = _turns(8)
    long_base = _turns(12)
    messages = [
        recent_base[0],
        recent_base[2],
        {"role": "user", "content": "先列一下今天的计划"},
    ]
    now = int(time.time())
    recent = _history(recent_base, "recent", now)
    longer = _history(long_base, "longer", now - 3600)
    plan, picked = native_agent.plan_history_turn_multi(
        [longer, recent], messages, "a1", payload_chars=500
    )
    assert plan.mode == "anchor"
    assert picked is not None and picked.conversation_id == "recent"


def test_native_ignores_stale_session_on_commit(config) -> None:
    """闲置超过 24 小时的原生任务不再回灌工具结果。"""

    seen: list[tuple[str, dict]] = []
    app, client = make_app(config, CREATE_EVENTS, seen=seen)
    with client:
        prepare_account(app)
        first = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "北京天气"}],
                "tools": TOOLS,
            },
        )
        assert first.status_code == 200, first.text
        with app.state.accounts.db.tx() as conn:
            conn.execute(
                "UPDATE native_sessions SET updated_at = ?",
                (int(time.time()) - native_agent.HISTORY_IDLE_TTL - 60,),
            )
        second = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [
                    {"role": "user", "content": "北京天气"},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"北京"}',
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_1",
                        "content": "晴 25 度",
                    },
                ],
                "tools": TOOLS,
            },
        )
        assert second.status_code == 200, second.text
        assert [kind for kind, _ in seen if kind == "commit"] == []
        assert len([kind for kind, _ in seen if kind == "create"]) == 2


def test_followup_tail_only_accepts_results_then_user_input() -> None:
    session = native_agent.NativeSession(
        conversation_key="k",
        conversation_id="c",
        task_id="t",
        agent_run_id="r",
        account_id="a1",
        request_seq=1,
        pending=[
            {"id": "call_1", "name": "mcp_local_get_weather", "arguments": "{}"}
        ],
    )
    base = [{"role": "user", "content": "北京天气"}]
    extra = {"role": "user", "content": "顺便看看上海"}
    # 发起调用的 assistant 消息留在服务端历史里，只发它之后的
    assert native_agent.followup_tail(
        session, base + [WEATHER_CALL, WEATHER_RESULT, extra]
    ) == [WEATHER_RESULT, extra]
    # 结果缺失、重复、夹着别的工具或助手消息：都不续，交给整段重放
    assert native_agent.followup_tail(session, base + [WEATHER_CALL, extra]) is None
    assert (
        native_agent.followup_tail(
            session, base + [WEATHER_CALL, WEATHER_RESULT, WEATHER_RESULT, extra]
        )
        is None
    )
    assert (
        native_agent.followup_tail(
            session,
            base
            + [
                WEATHER_CALL,
                {"role": "tool", "tool_call_id": "call_9", "content": "x"},
                WEATHER_RESULT,
                extra,
            ],
        )
        is None
    )
    assert (
        native_agent.followup_tail(
            session,
            base
            + [WEATHER_CALL, {"role": "assistant", "content": "x"}, WEATHER_RESULT, extra],
        )
        is None
    )
    # 没有发起这些调用的 assistant 消息
    assert native_agent.followup_tail(session, base + [WEATHER_RESULT, extra]) is None


def test_plan_followup_turn_needs_history_of_same_task() -> None:
    base = [{"role": "user", "content": "北京天气"}]
    extra = {"role": "user", "content": "顺便看看上海"}
    messages = base + [WEATHER_CALL, WEATHER_RESULT, extra]

    def session(**fields) -> native_agent.NativeSession:
        values = dict(
            conversation_key="k",
            conversation_id="c",
            task_id="t",
            agent_run_id="r",
            account_id="a1",
            request_seq=1,
            pending=[
                {"id": "call_1", "name": "mcp_local_get_weather", "arguments": "{}"}
            ],
        )
        values.update(fields)
        return native_agent.NativeSession(**values)

    state = native_agent.NativeHistory(
        conversation_key="k",
        conversation_id="c",
        account_id="a1",
        history_ids=["h1", "h2"],
        covered=[native_agent.message_fingerprint(message) for message in base],
    )
    plan = native_agent.plan_followup_turn(state, session(), messages, "a1")
    assert plan.mode == "followup"
    assert plan.conversation_id == "c"
    assert plan.history_ids == ["h1", "h2"]
    assert plan.tail == [WEATHER_RESULT, extra]

    # 历史与任务不在同一个会话或账号上、没有历史、接近上限：都整段重放
    assert native_agent.plan_followup_turn(state, session(), messages, "a2").mode == "replay"
    assert (
        native_agent.plan_followup_turn(state, session(account_id="a2"), messages, "a1").mode
        == "replay"
    )
    assert (
        native_agent.plan_followup_turn(
            state, session(conversation_id="c2"), messages, "a1"
        ).mode
        == "replay"
    )
    assert (
        native_agent.plan_followup_turn(None, session(), messages, "a1").mode
        == "replay"
    )
    assert native_agent.plan_followup_turn(state, None, messages, "a1").mode == "replay"
    state.history_ids = [
        f"h{i}" for i in range(native_agent.HISTORY_ID_LIMIT + 1)
    ]
    assert native_agent.plan_followup_turn(state, session(), messages, "a1").mode == "replay"


def test_adapt_collects_history_ids_and_flags_missing() -> None:
    import asyncio

    async def events():
        yield {"event": "task_created", "data": {"task_id": "t", "agent_run_id": "r"}}
        yield {"event": "history", "data": {"history_data": {"history_id": "h1"}}}
        yield {"event": "history", "data": {"history_data": {"history_id": "h1"}}}
        yield {"event": "history", "data": {"history_data": {"history_id": "h2"}}}
        yield {"event": "thought", "data": {"thought": "答", "reasoning_content": ""}}
        yield {"event": "turn_completion", "data": {"task_completion": True}}

    async def missing_events():
        yield {"event": "history", "data": {"history_data": {"history_id": "h9"}}}
        yield {"event": "missing_history", "data": {"history_id_list": ["h0"]}}

    async def consume(source):
        turn = native_agent.NativeTurn(conversation_id="c")
        return [
            event
            async for event in native_agent.adapt(source(), turn, {})
        ], turn

    out, turn = asyncio.run(consume(events))
    # history 事件不往下游透传
    assert [event["event"] for event in out] == ["text_delta", "turn_completion"]
    assert turn.history_ids == ["h1", "h2"]
    assert turn.completed and not turn.missing_history

    _out, turn = asyncio.run(consume(missing_events))
    assert turn.missing_history and not turn.completed


def test_build_commit_body_clips_oversized_tool_result(config) -> None:
    """超过回灌上限的工具结果由网关先截断，并告诉模型省略了多少。"""

    def commit(content):
        body = native_agent.build_commit_body(
            conversation_id="c",
            task_id="t",
            request_seq=2,
            pending=[{"id": "call_1", "name": "read_file", "agent_run_id": "run-1"}],
            contents={"call_1": content},
            user_id="u",
            device_id="d",
        )
        return json.loads(body["toolcall_results"][0]["toolcall_resp"])["content"][0][
            "text"
        ]

    big = "HEAD" + "x" * (native_agent.TOOL_RESULT_LIMIT + 10000) + "TAILEND"
    text = commit(big)
    # 总量压在上游保留上限之内，头尾都还在
    assert len(text) <= native_agent.TOOL_RESULT_LIMIT
    assert text.startswith("HEAD") and text.endswith("TAILEND")
    omitted = len(big) - native_agent.TOOL_RESULT_HEAD - native_agent.TOOL_RESULT_TAIL
    assert f"省略 {omitted} 字符" in text
    assert f"原文共 {len(big)} 字符" in text
    # 明确提示不要假设这就是全部
    assert "不要假设上面就是全部" in text

    # 上限之内原样发送，不加标记
    assert commit("晴 25 度") == "晴 25 度"
    exact = "y" * native_agent.TOOL_RESULT_LIMIT
    assert commit(exact) == exact
    # 图片等结构化内容也按文本截断
    assert commit([{"type": "text", "text": big}]).startswith("HEAD")


def test_build_create_body_accepts_session_and_history_ids(config) -> None:
    device = build_device()
    plain = native_agent.build_create_body(
        {"config_name": "test-model", "config_source": 1},
        config,
        device,
        conversation_id="conversation-1",
        prompt="你好",
        entries=[],
    )
    assert plain["session_id"] == "conversation-1"
    assert plain["user_input"]["id"] == "conversation-1"
    assert plain["history_id_list"] == []

    incremental = native_agent.build_create_body(
        {"config_name": "test-model", "config_source": 1},
        config,
        device,
        conversation_id="conversation-1",
        session_id="session-2",
        history_ids=["h1", "h2"],
        prompt="上海呢",
        entries=[],
    )
    assert incremental["conversation_id"] == "conversation-1"
    assert incremental["session_id"] == "session-2"
    assert incremental["user_input"]["id"] == "session-2"
    assert incremental["history_id_list"] == ["h1", "h2"]
    assert incremental["server_history_cache_limit"] == 1000
    assert incremental["user_input"]["messages"][0]["text_content"] == "上海呢"


def test_native_server_history_second_turn_sends_only_new_message(config) -> None:
    seen: list[tuple[str, dict]] = []
    config.native_server_history = True
    app, client = make_app(
        config,
        seen=seen,
        commit_events=TOOL_COMMIT,
        create_queue=[FIRST_CREATE, SECOND_CREATE],
    )
    with client:
        prepare_account(app)
        messages = run_weather_rounds(client)
        third = post_chat(client, messages)
        assert third.status_code == 200, third.text
        assert third.json()["choices"][0]["message"]["content"] == "上海多云"

        creates = payloads(seen, "create")
        assert len(creates) == 2
        # 首轮：新会话，没有历史可引用
        assert creates[0]["history_id_list"] == []
        assert creates[0]["session_id"] == creates[0]["conversation_id"]
        # 第三轮：会话 id 不变，session_id 新建，只发新消息，历史靠 ID 引用
        second = creates[1]
        assert second["conversation_id"] == creates[0]["conversation_id"]
        assert second["session_id"] != second["conversation_id"]
        assert second["user_input"]["id"] == second["session_id"]
        assert second["history_id_list"] == ["h1", "h2", "h3", "h4"]
        text = second["user_input"]["messages"][0]["text_content"]
        assert "上海呢" in text and "北京天气" not in text and "晴 25 度" not in text

        queries = payloads(seen, "query")
        assert [query["history_id_list"] for query in queries] == [
            ["h1", "h2", "h3", "h4"]
        ]
        assert wait_for_seen(seen, "sync", 3)
        assert [sync["received"] for sync in payloads(seen, "sync")] == [
            ["h1", "h2"],
            ["h3", "h4"],
            ["h5", "h6"],
        ]
        with app.state.accounts.db.read() as conn:
            rows = conn.execute("SELECT * FROM native_history").fetchall()
        assert len(rows) == 1
        assert json.loads(rows[0]["history_ids"]) == ["h1", "h2", "h3", "h4", "h5", "h6"]
        assert rows[0]["conversation_id"] == creates[0]["conversation_id"]


def test_native_server_history_replays_when_history_changes(config) -> None:
    seen: list[tuple[str, dict]] = []
    config.native_server_history = True
    app, client = make_app(
        config,
        seen=seen,
        commit_events=TOOL_COMMIT,
        create_queue=[FIRST_CREATE, SECOND_CREATE],
    )
    with client:
        prepare_account(app)
        messages = run_weather_rounds(client)
        # 客户端改写了之前的工具结果，与已存的历史对不上（首条消息没动，
        # 所以还是同一个会话键）
        messages[2]["content"] = "雨 10 度"
        third = post_chat(client, messages)
        assert third.status_code == 200, third.text

        creates = payloads(seen, "create")
        assert len(creates) == 2
        assert creates[1]["history_id_list"] == []
        assert creates[1]["conversation_id"] != creates[0]["conversation_id"]
        text = creates[1]["user_input"]["messages"][0]["text_content"]
        assert "雨 10 度" in text and "上海呢" in text
        # 对不上就不去问服务端
        assert payloads(seen, "query") == []
        # 改写后的这一轮成为新会话的历史起点，旧会话作为另一条分支保留
        with app.state.accounts.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM native_history ORDER BY rowid"
            ).fetchall()
        assert len(rows) == 2
        assert rows[0]["conversation_id"] == creates[0]["conversation_id"]
        assert json.loads(rows[1]["history_ids"]) == ["h5", "h6"]
        assert rows[1]["conversation_id"] == creates[1]["conversation_id"]


def test_native_server_history_replays_when_server_reports_missing(config) -> None:
    seen: list[tuple[str, dict]] = []
    config.native_server_history = True
    app, client = make_app(
        config,
        seen=seen,
        commit_events=TOOL_COMMIT,
        create_queue=[FIRST_CREATE, SECOND_CREATE],
        query_response={"missing": ["h1"], "code": None, "message": None},
    )
    with client:
        prepare_account(app)
        messages = run_weather_rounds(client)
        third = post_chat(client, messages)
        assert third.status_code == 200, third.text

        creates = payloads(seen, "create")
        assert len(payloads(seen, "query")) == 1
        assert creates[1]["history_id_list"] == []
        assert creates[1]["conversation_id"] != creates[0]["conversation_id"]
        assert "北京天气" in creates[1]["user_input"]["messages"][0]["text_content"]


def test_native_history_disabled_keeps_full_replay(config) -> None:
    seen: list[tuple[str, dict]] = []
    assert config.native_server_history is False
    app, client = make_app(
        config,
        seen=seen,
        commit_events=TOOL_COMMIT,
        create_queue=[FIRST_CREATE, SECOND_CREATE],
    )
    with client:
        prepare_account(app)
        messages = run_weather_rounds(client)
        third = post_chat(client, messages)
        assert third.status_code == 200, third.text

        creates = payloads(seen, "create")
        assert len(creates) == 2
        assert creates[1]["history_id_list"] == []
        assert creates[1]["conversation_id"] != creates[0]["conversation_id"]
        assert creates[1]["session_id"] == creates[1]["conversation_id"]
        text = creates[1]["user_input"]["messages"][0]["text_content"]
        assert "北京天气" in text and "上海呢" in text
        assert payloads(seen, "query") == []
        with app.state.accounts.db.read() as conn:
            rows = conn.execute("SELECT * FROM native_history").fetchall()
        assert rows == []


FOLLOWUP_ANSWER = "北京晴，上海多云"
# WEATHER_RESULT 会被别的用例改写，这里用自己的
FRESH_RESULT = {"role": "tool", "tool_call_id": "call_1", "content": "晴 25 度"}

FOLLOWUP_CREATE = [
    ("task_created", {"task_id": "task-2", "agent_run_id": "run-2"}),
    history_event("h3"),
    ("thought", {"thought": FOLLOWUP_ANSWER, "reasoning_content": ""}),
    history_event("h4", "llm_default"),
    ("token_usage", {"usage": {"prompt_tokens": 20, "completion_tokens": 5}}),
    ("turn_completion", {"task_completion": True}),
]

THIRD_CREATE = [
    ("task_created", {"task_id": "task-3", "agent_run_id": "run-3"}),
    history_event("h5"),
    ("thought", {"thought": "天津阴", "reasoning_content": ""}),
    history_event("h6", "llm_default"),
    ("token_usage", {"usage": {"prompt_tokens": 24, "completion_tokens": 5}}),
    ("turn_completion", {"task_completion": True}),
]


def test_native_followup_continues_with_server_history(config) -> None:
    seen: list[tuple[str, dict]] = []
    config.native_server_history = True
    app, client = make_app(
        config,
        seen=seen,
        create_queue=[FIRST_CREATE, FOLLOWUP_CREATE, THIRD_CREATE],
    )
    with client:
        prepare_account(app)
        first = post_chat(client, [{"role": "user", "content": "北京天气"}])
        assert first.status_code == 200, first.text
        # 工具结果之后夹带用户输入：commit 接不住，但历史都在服务端，
        # 引用它、只发工具结果和追加的那句话
        followup = [
            {"role": "user", "content": "北京天气"},
            WEATHER_CALL,
            FRESH_RESULT,
            {"role": "user", "content": "顺便看看上海"},
        ]
        second = post_chat(client, followup)
        assert second.status_code == 200, second.text
        assert second.json()["choices"][0]["message"]["content"] == FOLLOWUP_ANSWER

        assert "commit" not in [kind for kind, _payload in seen]
        creates = payloads(seen, "create")
        assert len(creates) == 2
        continued = creates[1]
        assert continued["conversation_id"] == creates[0]["conversation_id"]
        assert continued["session_id"] != continued["conversation_id"]
        assert continued["history_id_list"] == ["h1", "h2"]
        text = continued["user_input"]["messages"][0]["text_content"]
        assert "晴 25 度" in text and "顺便看看上海" in text
        assert "北京天气" not in text
        assert [query["history_id_list"] for query in payloads(seen, "query")] == [
            ["h1", "h2"]
        ]

        # 之后的新一轮照常增量续接，历史 ID 接着攒
        third = post_chat(
            client,
            followup
            + [
                {"role": "assistant", "content": FOLLOWUP_ANSWER},
                {"role": "user", "content": "天津呢"},
            ],
        )
        assert third.status_code == 200, third.text
        assert third.json()["choices"][0]["message"]["content"] == "天津阴"
        creates = payloads(seen, "create")
        assert len(creates) == 3
        assert creates[2]["conversation_id"] == creates[0]["conversation_id"]
        assert creates[2]["history_id_list"] == ["h1", "h2", "h3", "h4"]
        text = creates[2]["user_input"]["messages"][0]["text_content"]
        assert "天津呢" in text and "晴 25 度" not in text


def test_native_followup_replays_when_server_reports_missing(config) -> None:
    seen: list[tuple[str, dict]] = []
    config.native_server_history = True
    app, client = make_app(
        config,
        seen=seen,
        create_queue=[FIRST_CREATE, SECOND_CREATE],
        query_response={"missing": ["h1"], "code": None, "message": None},
    )
    with client:
        prepare_account(app)
        first = post_chat(client, [{"role": "user", "content": "北京天气"}])
        assert first.status_code == 200, first.text
        second = post_chat(
            client,
            [
                {"role": "user", "content": "北京天气"},
                WEATHER_CALL,
                FRESH_RESULT,
                {"role": "user", "content": "顺便看看上海"},
            ],
        )
        assert second.status_code == 200, second.text
        assert len(payloads(seen, "query")) == 1
        creates = payloads(seen, "create")
        assert len(creates) == 2
        # 服务端缺历史：退回整段重放，内容和追加的指令都不能丢
        assert creates[1]["history_id_list"] == []
        assert creates[1]["conversation_id"] != creates[0]["conversation_id"]
        text = creates[1]["user_input"]["messages"][0]["text_content"]
        assert "北京天气" in text and "晴 25 度" in text and "顺便看看上海" in text


def test_native_followup_switch_off_keeps_full_replay(config) -> None:
    seen: list[tuple[str, dict]] = []
    config.native_server_history = True
    config.native_followup_history = False
    app, client = make_app(
        config, seen=seen, create_queue=[FIRST_CREATE, SECOND_CREATE]
    )
    with client:
        prepare_account(app)
        first = post_chat(client, [{"role": "user", "content": "北京天气"}])
        assert first.status_code == 200, first.text
        second = post_chat(
            client,
            [
                {"role": "user", "content": "北京天气"},
                WEATHER_CALL,
                FRESH_RESULT,
                {"role": "user", "content": "顺便看看上海"},
            ],
        )
        assert second.status_code == 200, second.text
        creates = payloads(seen, "create")
        assert creates[1]["history_id_list"] == []
        assert creates[1]["conversation_id"] != creates[0]["conversation_id"]
        text = creates[1]["user_input"]["messages"][0]["text_content"]
        assert "北京天气" in text and "顺便看看上海" in text
        assert payloads(seen, "query") == []


def test_native_followup_replays_when_tool_results_incomplete(config) -> None:
    seen: list[tuple[str, dict]] = []
    config.native_server_history = True
    # 首轮并行发起两个调用
    two_calls = FIRST_CREATE[:5] + [
        (
            "tool_call",
            {
                "toolcall_id": "call_2",
                "tool_name": "mcp_local_get_weather",
                "arguments": '{"city":"上海"}',
            },
        )
    ] + FIRST_CREATE[5:]
    app, client = make_app(
        config, seen=seen, create_queue=[two_calls, SECOND_CREATE]
    )
    with client:
        prepare_account(app)
        first = post_chat(client, [{"role": "user", "content": "北京和上海天气"}])
        assert first.status_code == 200, first.text
        calls = first.json()["choices"][0]["message"]["tool_calls"]
        assert [call["id"] for call in calls] == ["call_1", "call_2"]
        # 只回灌了其中一个结果就追加用户输入：另一个调用还没结果，不能续
        second = post_chat(
            client,
            [
                {"role": "user", "content": "北京和上海天气"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city":"北京"}',
                            },
                        },
                        {
                            "id": "call_2",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city":"上海"}',
                            },
                        },
                    ],
                },
                WEATHER_RESULT,
                {"role": "user", "content": "顺便看看天津"},
            ],
        )
        assert second.status_code == 200, second.text
        assert "commit" not in [kind for kind, _payload in seen]
        creates = payloads(seen, "create")
        assert creates[1]["history_id_list"] == []
        assert creates[1]["conversation_id"] != creates[0]["conversation_id"]
        assert payloads(seen, "query") == []


def test_native_history_store_records_and_clears(config) -> None:
    from app.db import Database

    db = Database(config.db_path)
    db.migrate()
    store = native_agent.NativeHistoryStore(db)
    first = [{"role": "user", "content": "一"}]
    second = first + [{"role": "assistant", "content": "答"}, {"role": "user", "content": "二"}]
    store.record("k", "c1", "a1", ["h1", "h2"], first)
    state = store.get("k")
    assert state.history_ids == ["h1", "h2"] and state.covered == [
        native_agent.message_fingerprint(first[0])
    ]
    # 同一会话：追加并去重，覆盖位置前移
    store.record("k", "c1", "a1", ["h2", "h3"], second)
    state = store.get("k")
    assert state.history_ids == ["h1", "h2", "h3"]
    assert len(state.covered) == 3
    # 换了会话：新会话从这轮重新起算，旧会话作为另一条分支保留
    store.record("k", "c2", "a2", ["h9"], second)
    state = store.get("k", "c2")
    assert state is not None and state.history_ids == ["h9"]
    assert store.get("k").conversation_id == "c2"
    assert store.get("k", "c1").history_ids == ["h1", "h2", "h3"]
    store.clear("k", "c1")
    assert store.get("k", "c1") is None
    assert store.get("k", "c2") is not None
    store.clear("k")
    assert store.get("k") is None


def test_native_compact_notice_precedes_summary(config, monkeypatch) -> None:
    """压缩提示必须先于 AI 总结到达：否则首字被几十秒的总结压住。"""

    import asyncio
    import threading

    seen: list[tuple[str, dict]] = []
    config.native_server_history = True
    config.native_history_ratio = 0.5
    config.native_compact_summary = True
    config.native_compact_notice = True
    app, _client = make_app(
        config,
        seen=seen,
        commit_events=TOOL_COMMIT,
        create_queue=[FIRST_CREATE, SECOND_CREATE],
    )
    release = threading.Event()
    summary_finished = threading.Event()

    async def slow_summary(*args, **kwargs) -> str:
        await asyncio.to_thread(release.wait, 5)
        summary_finished.set()
        return "历史摘要"

    monkeypatch.setattr(native_agent, "summarize_history", slow_summary)

    # TestClient 会把整条响应读完才返回，看不到首字时机：这里直接用 ASGI 传输
    async def run() -> str:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=10
        ) as stream_client:
            prepare_account(app)
            headers = {"Authorization": "Bearer test-key"}
            first = await stream_client.post(
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "ide-test-model",
                    "messages": [{"role": "user", "content": "北京天气"}],
                    "tools": TOOLS,
                },
            )
            assert first.status_code == 200, first.text
            tool_turn = [
                {"role": "user", "content": "北京天气"},
                WEATHER_CALL,
                WEATHER_RESULT,
            ]
            second = await stream_client.post(
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "ide-test-model",
                    "messages": tool_turn,
                    "tools": TOOLS,
                },
            )
            assert second.status_code == 200, second.text
            # 上一轮是空轮：这一轮整段重建，会先跑 AI 总结
            with app.state.accounts.db.tx() as conn:
                conn.execute(
                    "UPDATE native_history SET needs_rebase = 1, "
                    "prompt_tokens = 40000"
                )
            messages = tool_turn + [
                {"role": "assistant", "content": "北京晴"},
                {"role": "user", "content": "上海呢"},
            ]
            # 响应头之后到底何时出首字，要看真实的逐块收发；ASGITransport
            # 与 TestClient 都会把整条响应读完才返回，所以这里自己驱动 ASGI。
            payload = json.dumps(
                {
                    "model": "ide-test-model",
                    "messages": messages,
                    "tools": TOOLS,
                    "stream": True,
                }
            ).encode("utf-8")
            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "headers": [
                    (b"authorization", b"Bearer test-key"),
                    (b"content-type", b"application/json"),
                    (b"host", b"test"),
                ],
                "scheme": "http",
                "path": "/v1/chat/completions",
                "raw_path": b"/v1/chat/completions",
                "query_string": b"",
                "server": ("test", 80),
                "client": ("127.0.0.1", 12345),
                "root_path": "",
            }
            queue: asyncio.Queue = asyncio.Queue()
            request_sent = False

            async def receive() -> dict:
                nonlocal request_sent
                if not request_sent:
                    request_sent = True
                    return {
                        "type": "http.request",
                        "body": payload,
                        "more_body": False,
                    }
                await asyncio.sleep(3600)
                return {"type": "http.disconnect"}

            async def send(message: dict) -> None:
                await queue.put(message)

            task = asyncio.create_task(app(scope, receive, send))
            chunks: list[str] = []
            try:
                while True:
                    message = await asyncio.wait_for(queue.get(), 8)
                    if message["type"] == "http.response.start":
                        assert message["status"] == 200
                        continue
                    chunk = message.get("body", b"").decode()
                    chunks.append(chunk)
                    if "正在压缩上下文" in chunk:
                        # 总结还卡在 5 秒等待里，提示已经到了
                        assert not summary_finished.is_set()
                        break
                    assert message.get("more_body", False), "".join(chunks)
            finally:
                release.set()
                try:
                    while True:
                        message = await asyncio.wait_for(queue.get(), 8)
                        if message["type"] != "http.response.body":
                            continue
                        chunks.append(message.get("body", b"").decode())
                        if not message.get("more_body", False):
                            break
                finally:
                    await task
            return "".join(chunks)

    out = asyncio.run(run())
    # 总结完成后照常回答
    assert summary_finished.is_set()
    assert "上海多云" in out


REASONING_ONLY_CREATE = [
    ("agent_identity", {"agent_type": "solo_agent"}),
    ("task_created", {"task_id": "task-1", "agent_run_id": "run-1"}),
    # thought 为空、只有 reasoning_content：这一轮只产出思考
    ("thought", {"thought": "", "reasoning_content": "我先规划一下"}),
    ("turn_completion", {"task_completion": True}),
]


def test_native_recovers_reasoning_only_turn(config) -> None:
    """只出思考没发调用：同一请求里自动重建一轮，用户不用手动重试。"""

    seen: list[tuple[str, dict]] = []
    config.reasoning_as_content = True
    app, client = make_app(
        config,
        seen=seen,
        create_queue=[REASONING_ONLY_CREATE, SECOND_CREATE],
    )
    with client:
        prepare_account(app)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "帮我调一下计划"}],
                "tools": TOOLS,
                "stream": True,
            },
        )
        assert response.status_code == 200, response.text
        assert '"error"' not in response.text
        assert "上海多云" in response.text
    # 第一次只出思考，自动重开了一轮
    assert len(payloads(seen, "create")) == 2


def test_native_recovers_reasoning_only_turn_nonstream(config) -> None:
    """非流式同样自动重建，不把 502 丢给客户端。"""

    seen: list[tuple[str, dict]] = []
    config.reasoning_as_content = True
    app, client = make_app(
        config,
        seen=seen,
        create_queue=[REASONING_ONLY_CREATE, SECOND_CREATE],
    )
    with client:
        prepare_account(app)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "帮我调一下计划"}],
                "tools": TOOLS,
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["choices"][0]["message"]["content"] == "上海多云"
    assert len(payloads(seen, "create")) == 2


# ---------------------------------------------------------------------------
# 网关代答：模型调了客户端没有声明的上游内置工具


def builtin_call(call_id: str, name: str, arguments: str = "{}") -> tuple:
    return (
        "tool_call",
        {"toolcall_id": call_id, "tool_name": name, "arguments": arguments},
    )


UNSUPPORTED_CREATE = [
    ("agent_identity", {"agent_type": "solo_agent"}),
    ("task_created", {"task_id": "task-1", "agent_run_id": "run-1"}),
    ("thought", {"thought": "先开个新上下文。", "reasoning_content": ""}),
    builtin_call("call_9", "new_context"),
    ("token_usage", {"usage": {"prompt_tokens": 12, "completion_tokens": 3}}),
    ("turn_completion", {"task_completion": True}),
]

AFTER_REPLY = [
    ("thought", {"thought": "直接回答。", "reasoning_content": ""}),
    ("turn_completion", {"task_completion": True}),
]


def test_unsupported_calls_requires_every_call_to_be_unimplemented() -> None:
    back_map = {"mcp_local_get_weather": "get_weather"}
    done = {"completed": True, "task_id": "task-1"}
    turn = native_agent.NativeTurn(
        pending=[{"id": "c1", "name": "new_context", "arguments": "{}"}], **done
    )
    assert native_agent.unsupported_calls(turn, back_map)[0]["name"] == "new_context"
    # 客户端工具（含 run_mcp 包装）不算
    turn.pending = [{"id": "c1", "name": "mcp_local_get_weather", "arguments": "{}"}]
    assert native_agent.unsupported_calls(turn, back_map) == []
    turn.pending = [
        {
            "id": "c1",
            "name": "run_mcp",
            "arguments": '{"args":{"city":"北京"},"server_name":"local","tool_name":"get_weather"}',
        }
    ]
    assert native_agent.unsupported_calls(turn, back_map) == []
    # 和客户端工具混在一起：不代答
    turn.pending = [
        {"id": "c1", "name": "mcp_local_get_weather", "arguments": "{}"},
        {"id": "c2", "name": "new_context", "arguments": "{}"},
    ]
    assert native_agent.unsupported_calls(turn, back_map) == []
    # 没收尾、没有任务、没有调用：不代答
    assert native_agent.unsupported_calls(
        native_agent.NativeTurn(pending=turn.pending, task_id="task-1"), back_map
    ) == []
    assert native_agent.unsupported_calls(
        native_agent.NativeTurn(pending=turn.pending, completed=True), back_map
    ) == []
    assert native_agent.unsupported_calls(native_agent.NativeTurn(**done), back_map) == []


def test_unsupported_calls_keeps_mapped_builtin_subagent() -> None:
    back_map = {"mcp_local_Agent": "Agent"}
    turn = native_agent.NativeTurn(
        completed=True,
        task_id="task-1",
        pending=[
            {
                "id": "c1",
                "name": "Task",
                "patch": {"description": "x", "query": "y"},
                "arguments": "",
            }
        ],
    )
    target = native_agent.subagent_target(
        [
            {
                "type": "function",
                "function": {
                    "name": "Agent",
                    "description": "launch a subagent",
                    "parameters": {
                        "type": "object",
                        "properties": {"prompt": {"type": "string"}},
                    },
                },
            }
        ],
        back_map,
    )
    # 客户端声明了子代理工具：内置 Task 已映射，不能代答
    assert native_agent.unsupported_calls(turn, back_map, target) == []
    # 没声明：才轮到网关代答
    assert native_agent.unsupported_calls(turn, back_map, None) != []


def test_adapt_sends_no_call_header_for_unsupported_tool() -> None:
    import asyncio

    async def events():
        yield {"event": "tool_call", "data": {"toolcall_id": "c1", "tool_name": "new_context", "arguments": "{}"}}
        yield {"event": "tool_call", "data": {"toolcall_id": "c1", "tool_name": "new_context", "arguments": '{"a":1}'}}
        yield {"event": "turn_completion", "data": {}}

    async def consume():
        turn = native_agent.NativeTurn(conversation_id="c", task_id="t")
        return [
            event["event"]
            async for event in native_agent.adapt(events(), turn, {"mcp_local_get_weather": "get_weather"})
        ]

    # 没有调用头（调用最终由网关代答，不会交到客户端手里）
    names = asyncio.run(consume())
    assert "tool_call" in names and "tool_call_start" not in names


def test_adapt_opens_run_mcp_header_from_partial_arguments() -> None:
    import asyncio

    async def events():
        # 参数还没写完（不是合法 JSON），但 tool_name 已经出现
        yield {
            "event": "tool_call",
            "data": {
                "toolcall_id": "c9",
                "tool_name": "run_mcp",
                "arguments": '{"server_name":"local","tool_name":"mcp_local_Bash","args":{"command":"echo ',
            },
        }
        yield {
            "event": "tool_call",
            "data": {
                "toolcall_id": "c9",
                "tool_name": "run_mcp",
                "arguments": '{"server_name":"local","tool_name":"mcp_local_Bash","args":{"command":"echo hi"}}',
            },
        }
        yield {"event": "turn_completion", "data": {}}

    async def consume():
        turn = native_agent.NativeTurn(conversation_id="c", task_id="t")
        return [
            event
            async for event in native_agent.adapt(
                events(), turn, {"mcp_local_Bash": "Bash"}
            )
        ]

    out = asyncio.run(consume())
    starts = [item for item in out if item["event"] == "tool_call_start"]
    # 参数生成期间就要能显示真实工具名，不能等整段参数成为合法 JSON
    assert starts and starts[0]["data"]["tool_call"]["name"] == "Bash"
    calls = [item for item in out if item["event"] == "tool_call"]
    assert calls and calls[0]["data"]["tool_calls"][0]["function"]["arguments"] == (
        '{"command":"echo hi"}'
    )
    # 真实工具名不在客户端声明里时，不能提前发头
    assert (
        native_agent.partial_client_tool(
            "run_mcp",
            '{"server_name":"local","tool_name":"mcp_local_Unknown"}',
            {"mcp_local_Bash": "Bash"},
        )
        == ""
    )


def test_gateway_replies_to_unsupported_builtin_tool(config) -> None:
    seen: list[tuple[str, dict]] = []
    app, client = make_app(
        config,
        seen=seen,
        create_queue=[UNSUPPORTED_CREATE],
        commit_queue=[AFTER_REPLY],
    )
    with client:
        prepare_account(app)
        response = post_chat(client, [{"role": "user", "content": "帮我整理一下"}])
        assert response.status_code == 200, response.text
        body = response.json()
        message = body["choices"][0]["message"]
        # 下游看到的是一条连续的回答，没有收到那个它不认识的工具调用
        assert message["content"] == "先开个新上下文。直接回答。"
        assert not message.get("tool_calls")
        assert body["trae"]["transport"] == "native"

        commits = payloads(seen, "commit")
        assert len(commits) == 1
        result = commits[0]["toolcall_results"][0]
        assert result["toolcall_id"] == "call_9"
        assert result["toolcall_name"] == "new_context"
        assert result["toolcall_status"] == "failed"
        assert result["agent_run_id"] == "run-1"
        assert commits[0]["request_seq"] == 2
        payload = json.loads(result["toolcall_resp"])
        assert payload["is_error"] is True
        assert "not available" in payload["content"][0]["text"]
        # 最终回答没有待回灌的调用
        with app.state.accounts.db.read() as conn:
            assert conn.execute("SELECT COUNT(*) AS n FROM native_sessions").fetchone()["n"] == 0


def test_gateway_replies_to_unsupported_tool_when_streaming(config) -> None:
    seen: list[tuple[str, dict]] = []
    app, client = make_app(
        config,
        seen=seen,
        create_queue=[UNSUPPORTED_CREATE],
        commit_queue=[AFTER_REPLY],
    )
    with client:
        prepare_account(app)
        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "帮我整理一下"}],
                "tools": TOOLS,
                "stream": True,
            },
        ) as response:
            assert response.status_code == 200
            text = "".join(chunk for chunk in response.iter_text())
        assert "先开个新上下文。" in text and "直接回答。" in text
        assert "tool_calls" not in text and "new_context" not in text
        assert len(payloads(seen, "commit")) == 1


def test_gateway_passes_through_when_mixed_with_client_tool(config) -> None:
    seen: list[tuple[str, dict]] = []
    mixed = list(UNSUPPORTED_CREATE)[:-2] + [
        builtin_call("call_1", "mcp_local_get_weather", '{"city":"北京"}'),
        ("turn_completion", {"task_completion": True}),
    ]
    app, client = make_app(config, seen=seen, create_queue=[mixed])
    with client:
        prepare_account(app)
        response = post_chat(client, [{"role": "user", "content": "查天气"}])
        assert response.status_code == 200, response.text
        calls = response.json()["choices"][0]["message"]["tool_calls"]
        # 混着客户端工具时不代答。翻译层只认声明过的工具，那个内置调用到不了
        # 客户端，但仍留在待回灌列表里，与代答之前一致
        assert [call["function"]["name"] for call in calls] == ["get_weather"]
        assert payloads(seen, "commit") == []


def test_gateway_passes_through_when_reply_fails(config) -> None:
    seen: list[tuple[str, dict]] = []
    app, client = make_app(
        config,
        seen=seen,
        create_queue=[UNSUPPORTED_CREATE],
        commit_status=500,
    )
    with client:
        prepare_account(app)
        response = post_chat(client, [{"role": "user", "content": "帮我整理一下"}])
        assert response.status_code == 200, response.text
        message = response.json()["choices"][0]["message"]
        # 代答没接上：退回代答之前的行为。翻译层只认声明过的工具，那个内置
        # 调用到不了客户端，所以下游只拿到思考文本
        assert message["content"] == "先开个新上下文。"
        assert not message.get("tool_calls")
        assert len(payloads(seen, "commit")) == 1


def test_gateway_stops_replying_after_round_limit(config) -> None:
    seen: list[tuple[str, dict]] = []
    again = [
        builtin_call("call_10", "new_context"),
        ("turn_completion", {"task_completion": True}),
    ]
    app, client = make_app(
        config,
        seen=seen,
        create_queue=[UNSUPPORTED_CREATE],
        commit_queue=[list(again), list(again)],
    )
    with client:
        prepare_account(app)
        response = post_chat(client, [{"role": "user", "content": "帮我整理一下"}])
        assert response.status_code == 200, response.text
        # 代答两轮后模型还在调，不再继续，退回代答之前的行为
        assert len(payloads(seen, "commit")) == native_agent.MAX_AUTO_ROUNDS
        assert not response.json()["choices"][0]["message"].get("tool_calls")


def test_render_messages_reports_trim_stats() -> None:
    messages = [
        {"role": "user", "content": "甲" * 200},
        {"role": "assistant", "content": "乙" * 200},
        {"role": "user", "content": "丙" * 200},
    ]
    stats: dict = {}
    text = native_agent.render_messages(messages, 120, stats=stats)
    assert stats["truncated"] is True
    assert stats["before"] > stats["after"] == len(text)
    assert "...[history truncated]..." in text

    stats = {}
    full = native_agent.render_messages(messages, 10_000, stats=stats)
    assert stats["truncated"] is False
    assert stats["before"] == stats["after"] == len(full)


def test_native_uploads_multiple_images(config) -> None:
    """多图并发上传：每张都传，且顺序与消息里的次序一致。"""

    seen: list[tuple[str, dict]] = []
    app, client = make_app(config, CREATE_EVENTS, seen=seen, upload_ok=True)
    ide_upload.clear_cache()
    with client:
        prepare_account(app)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "两张图"},
                            {
                                "type": "image_url",
                                "image_url": "data:image/png;base64,QUJD",
                            },
                            {
                                "type": "image_url",
                                "image_url": "data:image/png;base64,REVG",
                            },
                        ],
                    }
                ],
                "tools": TOOLS,
            },
        )
        assert response.status_code == 200, response.text
        uploads = [payload for kind, payload in seen if kind == "upload_url"]
        puts = [payload for kind, payload in seen if kind == "upload_put"]
        assert len(uploads) == 2 and len(puts) == 2
        create = next(payload for kind, payload in seen if kind == "create")
        parts = create["user_input"]["messages"]
        assert [part["type"] for part in parts] == ["text", "image", "image"]


def _consume_native_error(data: dict) -> None:
    import asyncio

    async def events():
        yield {"event": "error", "data": data}

    async def consume() -> None:
        turn = native_agent.NativeTurn(conversation_id="c")
        async for _event in native_agent.adapt(events(), turn, {}):
            pass

    asyncio.run(consume())


def test_native_error_code_4031_is_not_account_fault() -> None:
    """4031 不带 message，只能按码归类；算成账号故障会冷却健康账号。"""

    from app.upstream.ide_chat import UpstreamError

    with pytest.raises(UpstreamError) as caught:
        _consume_native_error({"code": 4031})
    assert caught.value.account_fault is False
    assert "4031" in str(caught.value)
    # 调用方靠这个属性把「账号已失去该模型」记成 4031 限流；丢了就会
    # 退回按普通 502 换号，每个请求都在坏号上白烧一次。
    assert caught.value.code == "4031"


def test_native_invalid_tool_call_error_is_not_account_fault() -> None:
    """上游把工具调用写坏也当错误返回：换号重放没用，不该冷却账号。"""

    from app.upstream.ide_chat import UpstreamError

    with pytest.raises(UpstreamError) as caught:
        _consume_native_error(
            {
                "code": 4000,
                "message": (
                    "consecutive invalid tool call 5 times, "
                    "last invalid tool: Bash"
                ),
            }
        )
    assert caught.value.account_fault is False


def test_native_unknown_error_code_still_counts_as_account_fault() -> None:
    from app.upstream.ide_chat import UpstreamError

    with pytest.raises(UpstreamError) as caught:
        _consume_native_error({"code": 9999, "message": "token expired"})
    assert caught.value.account_fault is True


def test_error_is_account_fault_classification() -> None:
    assert native_agent.error_is_account_fault("4031", "") is False
    assert native_agent.error_is_account_fault(1005, "") is False
    assert native_agent.error_is_account_fault("9090", "") is False
    assert native_agent.error_is_account_fault("", "Param Is Invalid.") is False
    assert (
        native_agent.error_is_account_fault(
            "", "consecutive invalid tool call 5 times, last invalid tool: Bash"
        )
        is False
    )
    assert native_agent.error_is_account_fault("4011", "rate limited") is True


def test_detached_model_skips_account_after_4031(config) -> None:
    """4031 后该账号不再被选中：下一次请求不再先在它身上失败一次。"""

    from app.api import openai_routes

    openai_routes.MODEL_DETACHED.clear()
    seen: list[tuple[str, dict]] = []
    app, client = make_app(
        config,
        CREATE_EVENTS,
        seen=seen,
        create_queue=[[("error", {"code": 4031})]],
    )
    config.account_failover_limit = 2
    with client:
        prepare_account(app)
        with app.state.accounts.db.read() as conn:
            row = conn.execute(
                "SELECT id FROM accounts ORDER BY rowid LIMIT 1"
            ).fetchone()
        pinned = row["id"]
        token = make_jwt({"data": {"id": "user-2"}, "exp": 4102444800})
        app.state.accounts.add_manual(
            token=token,
            user_id="user-2",
            refresh_token="refresh-2",
            token_expires_at=int(time.time()) + 86400,
            device=build_device(),
        )
        payload = {
            "model": "ide-test-model",
            "messages": [{"role": "user", "content": "北京天气"}],
            "tools": TOOLS,
        }
        headers = {
            "Authorization": "Bearer test-key",
            "x-trae-account-id": pinned,
        }

        first = client.post("/v1/chat/completions", headers=headers, json=payload)
        assert first.status_code == 200, first.text
        assert openai_routes.model_detached(pinned, "ide-test-model")
        creates = sum(1 for kind, _ in seen if kind == "create")
        assert creates == 2

        second = client.post("/v1/chat/completions", headers=headers, json=payload)
        assert second.status_code == 200, second.text
        # 只暄一次 create：被摘除的账号直接跳过，不再白烧一次重试
        assert sum(1 for kind, _ in seen if kind == "create") == creates + 1


def test_detached_model_keeps_failing_over_until_healthy(config) -> None:
    """4031 是「这个号没有这个模型」，要一直换到健康号，不能第二次就收手。"""

    from app.api import openai_routes

    openai_routes.MODEL_DETACHED.clear()
    seen: list[tuple[str, dict]] = []
    app, client = make_app(
        config,
        seen=seen,
        create_queue=[
            [("error", {"code": 4031})],
            [("error", {"code": 4031})],
            CREATE_EVENTS,
        ],
    )
    config.account_failover_limit = 2
    try:
        with client:
            prepare_account(app)
            for index in (2, 3):
                app.state.accounts.add_manual(
                    token=make_jwt(
                        {"data": {"id": f"user-{index}"}, "exp": 4102444800}
                    ),
                    user_id=f"user-{index}",
                    refresh_token=f"refresh-{index}",
                    token_expires_at=int(time.time()) + 86400,
                    device=build_device(),
                )
            response = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={
                    "model": "ide-test-model",
                    "messages": [{"role": "user", "content": "北京天气"}],
                    "tools": TOOLS,
                },
            )
            assert response.status_code == 200, response.text
            # 前两个号被摘除后继续换号，第三个号成功
            assert sum(1 for kind, _ in seen if kind == "create") == 3
    finally:
        openai_routes.MODEL_DETACHED.clear()


def test_detached_model_failover_stops_at_ten_accounts(config) -> None:
    """全池都没这个模型时，最多试 10 个号就收手，不无限换号。"""

    from app.api import openai_routes

    openai_routes.MODEL_DETACHED.clear()
    seen: list[tuple[str, dict]] = []
    app, client = make_app(
        config,
        seen=seen,
        create_queue=[[("error", {"code": 4031})] for _ in range(12)],
    )
    config.account_failover_limit = 2
    try:
        with client:
            prepare_account(app)
            for index in range(2, 13):
                app.state.accounts.add_manual(
                    token=make_jwt(
                        {"data": {"id": f"user-{index}"}, "exp": 4102444800}
                    ),
                    user_id=f"user-{index}",
                    refresh_token=f"refresh-{index}",
                    token_expires_at=int(time.time()) + 86400,
                    device=build_device(),
                )
            response = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={
                    "model": "ide-test-model",
                    "messages": [{"role": "user", "content": "北京天气"}],
                    "tools": TOOLS,
                },
            )
            assert response.status_code == 502, response.text
            assert sum(1 for kind, _ in seen if kind == "create") == 10
    finally:
        openai_routes.MODEL_DETACHED.clear()


def test_stale_slot_does_not_force_rebase(config, monkeypatch) -> None:
    """客户端压缩后，对不上当前消息的旧大槽位不该把新一轮顶到重建 + 总结。"""

    seen: list[tuple[str, dict]] = []
    config.native_server_history = True
    config.native_history_ratio = 0.5
    config.native_compact_summary = True
    config.native_compact_notice = True
    app, client = make_app(
        config,
        seen=seen,
        commit_events=TOOL_COMMIT,
        create_queue=[FIRST_CREATE, SECOND_CREATE],
        query_response={"missing": [], "code": None, "message": None},
    )
    summaries: list[object] = []

    async def fake_summary(*args, **kwargs) -> str:
        summaries.append(args)
        return "历史摘要"

    monkeypatch.setattr(native_agent, "summarize_history", fake_summary)

    headers = {"Authorization": "Bearer test-key"}
    with client:
        prepare_account(app)
        first = client.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "北京天气"}],
                "tools": TOOLS,
            },
        )
        assert first.status_code == 200, first.text
        call = first.json()["choices"][0]["message"]["tool_calls"][0]
        tool_turn = [
            {"role": "user", "content": "北京天气"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": call["function"],
                    }
                ],
            },
            {"role": "tool", "tool_call_id": call["id"], "content": "晴 25 度"},
        ]
        second = client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": "ide-test-model", "messages": tool_turn, "tools": TOOLS},
        )
        assert second.status_code == 200, second.text

        with app.state.accounts.db.read() as conn:
            row = conn.execute(
                "SELECT conversation_key, account_id, conversation_id "
                "FROM native_history"
            ).fetchone()
        assert row is not None
        current = row["conversation_id"]
        # 造一条早已对不上当前消息、token 远超阈值的旧槽位：按旧逻辑它会把
        # 这一轮直接顶成「重建 + 总结」，即使真正要续接的是那条小会话。
        stale_covered = [
            native_agent.message_fingerprint(
                {"role": "user", "content": "另一个早就结束的任务"}
            )
        ]
        with app.state.accounts.db.tx() as conn:
            conn.execute(
                "INSERT INTO native_history(conversation_key, conversation_id, "
                "account_id, history_ids, covered, prompt_tokens, needs_rebase, "
                "updated_at) VALUES(?,?,?,?,?,?,0,?)",
                (
                    row["conversation_key"],
                    "stale-big",
                    row["account_id"],
                    json.dumps(["stale-h1"]),
                    json.dumps(stale_covered, ensure_ascii=False),
                    900000,
                    int(time.time()),
                ),
            )

        messages = tool_turn + [
            {"role": "assistant", "content": "北京晴"},
            {"role": "user", "content": "上海呢"},
        ]
        third = client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": "ide-test-model", "messages": messages, "tools": TOOLS},
        )
        assert third.status_code == 200, third.text
        assert summaries == []
        with app.state.accounts.db.read() as conn:
            left = conn.execute(
                "SELECT COUNT(*) AS n FROM native_history WHERE conversation_id = ?",
                (current,),
            ).fetchone()["n"]
        assert left == 1


def test_model_detached_expires_at_next_midnight() -> None:
    from app.api import openai_routes

    openai_routes.MODEL_DETACHED.clear()
    openai_routes.note_model_detached("acc", "m")
    assert openai_routes.model_detached("acc", "m") is True
    # 记到本地次日 0 点（额度按自然日重置），不是固定若干小时
    until = openai_routes.MODEL_DETACHED[("acc", "m")]
    local = time.localtime(until)
    assert (local.tm_hour, local.tm_min, local.tm_sec) == (0, 0, 0)
    assert until > time.time()
    assert until - time.time() <= 26 * 3600

    openai_routes.MODEL_DETACHED[("acc", "m")] = time.time() - 1
    assert openai_routes.model_detached("acc", "m") is False
    assert ("acc", "m") not in openai_routes.MODEL_DETACHED


def _rescue_fixtures():
    covered = [
        native_agent.message_fingerprint({"role": "user", "content": "a"}),
        native_agent.message_fingerprint({"role": "user", "content": "b"}),
        native_agent.message_fingerprint({"role": "assistant", "content": "ok"}),
        native_agent.message_fingerprint(
            {"role": "tool", "tool_call_id": "call_1", "content": "晴"}
        ),
    ]
    state = native_agent.NativeHistory(
        conversation_key="k",
        conversation_id="c1",
        account_id="a1",
        history_ids=["h1", "h2"],
        covered=covered,
        prompt_tokens=100,
    )
    session = native_agent.NativeSession(
        conversation_key="k",
        conversation_id="c1",
        task_id="t1",
        account_id="a1",
        pending=[{"id": "call_1", "name": "get_weather", "arguments": "{}"}],
    )
    return state, session


def test_dropped_pending_tail_fills_missing_result() -> None:
    """压缩视图丢了工具结果：补说明 + 新用户输入，接着用服务端历史。"""

    state, session = _rescue_fixtures()
    messages = [
        {"role": "user", "content": "a"},
        {"role": "user", "content": "b"},
        {"role": "user", "content": "继续"},
    ]
    tail = native_agent.dropped_pending_tail(state, session, messages)
    assert tail is not None
    assert [item["role"] for item in tail] == ["tool", "user"]
    assert tail[0]["tool_call_id"] == "call_1"
    assert "未回传" in tail[0]["content"]
    assert tail[1]["content"] == "继续"

    plan = native_agent.plan_dropped_pending_turn(state, session, tail, "a1")
    assert plan.mode == "followup"
    assert plan.conversation_id == "c1"
    assert plan.history_ids == ["h1", "h2"]


def test_dropped_pending_tail_rejects_new_task() -> None:
    state, session = _rescue_fixtures()
    assert (
        native_agent.dropped_pending_tail(
            state, session, [{"role": "user", "content": "你好"}]
        )
        is None
    )
    longer = [
        {"role": "user", "content": "a"},
        {"role": "user", "content": "b"},
        {"role": "user", "content": "c"},
        {"role": "user", "content": "d"},
        {"role": "user", "content": "e"},
    ]
    assert native_agent.dropped_pending_tail(state, session, longer) is None


def test_tool_call_dropped_without_declared_tools() -> None:
    """没声明工具时（原生只为图片而开）模型自造的调用不能透传。"""

    from app.api.openai_routes import OpenAIStreamTranslator

    translator = OpenAIStreamTranslator("m", tools_expected=False, tool_schemas={})
    assert translator._expand_calls("Bash", {"command": "ls"}) == []


def test_dropped_pending_result_continues_on_server_history(config) -> None:
    """客户端压缩视图把工具结果裁掉后，不整段重放，补结果继续服务端会话。"""

    config.native_server_history = True
    config.native_history_ratio = 0.875
    seen: list[tuple[str, dict]] = []
    app, client = make_app(
        config,
        seen=seen,
        create_queue=[FIRST_CREATE, SECOND_CREATE],
        query_response={"missing": [], "code": None, "message": None},
    )
    headers = {"Authorization": "Bearer test-key"}
    with client:
        prepare_account(app)
        first = client.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "ide-test-model",
                "messages": [
                    {"role": "user", "content": "a"},
                    {"role": "user", "content": "b"},
                    {"role": "user", "content": "北京天气"},
                ],
                "tools": TOOLS,
            },
        )
        assert first.status_code == 200, first.text
        with app.state.accounts.db.read() as conn:
            row = conn.execute("SELECT pending FROM native_sessions").fetchone()
        assert row is not None and "call_1" in row["pending"]

        # 第二轮：客户端压缩视图，工具结果整条不见了，只剩新指令
        second = client.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "ide-test-model",
                "messages": [
                    {"role": "user", "content": "a"},
                    {"role": "user", "content": "b"},
                    {"role": "user", "content": "继续"},
                ],
                "tools": TOOLS,
            },
        )
        assert second.status_code == 200, second.text
        creates = [payload for kind, payload in seen if kind == "create"]
        assert len(creates) == 2
        followup = creates[-1]
        assert followup["history_id_list"] == ["h1", "h2"]
        assert "未回传" in json.dumps(followup, ensure_ascii=False)
