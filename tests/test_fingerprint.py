from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import fingerprint
from app.main import create_app
from tests.test_anthropic_api import prepare, sse

STREAM = sse(("output", {"response": "hi"}), ("done", {"finish_reason": "stop"}))
TOOL = {
    "type": "function",
    "function": {
        "name": "ask_user",
        "description": "Ask Claude Code or Cline a question",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "Question for Codex"}
            },
        },
    },
}


@pytest.fixture(autouse=True)
def reset_rules():
    yield
    fingerprint._custom = []


def test_effective_rules_override_append_and_disable() -> None:
    custom = [
        {"source": "Claude Code", "target": "CC", "disabled": False},
        {"source": "Codex", "target": "", "disabled": True},
        {"source": "Windsurf", "target": "the IDE", "disabled": False},
    ]
    effective = fingerprint.effective_rules(custom)
    pairs = [(item["source"], item["target"], item["origin"]) for item in effective]
    # 内置规则保持原顺序；覆盖的标记为自定义，停用的被移除，新规则追加在最后
    assert pairs[0] == ("Claude Code", "CC", "custom")
    assert ("Codex", "the coding assistant", "builtin") not in pairs
    assert ("OpenAI Codex", "the coding assistant", "builtin") in pairs
    assert pairs[-1] == ("Windsurf", "the IDE", "custom")


def test_rewrite_is_literal_and_ordered() -> None:
    rules = [{"source": "ab", "target": "x"}, {"source": "xc", "target": "y"}]
    # 逐字匹配、按顺序应用：前一条的结果会被后一条继续替换
    assert fingerprint.rewrite("abc", rules) == "y"
    # 不做正则，也不会因为大小写不同而命中
    assert fingerprint.rewrite("a.b AB Abc", [{"source": "a.b", "target": "z"}]) == "z AB Abc"
    assert fingerprint.rewrite("plain", [{"source": "a.b", "target": "z"}]) == "plain"


def test_clean_request_only_touches_system_and_tool_descriptions() -> None:
    rules = fingerprint.effective_rules([])
    messages = [
        {"role": "system", "content": "You are Claude Code, Anthropic's official CLI."},
        {
            "role": "system",
            "content": [{"type": "text", "text": "Rules from Cline"}, {"type": "text", "text": "ok"}],
        },
        {"role": "developer", "content": "Built on OpenAI Codex"},
        {"role": "user", "content": "I use Claude Code and Cline at home"},
        {"role": "assistant", "content": "Claude Code here"},
        {"role": "tool", "tool_call_id": "c1", "content": "path/to/Cline/README.md"},
    ]
    tools = [json.loads(json.dumps(TOOL))]
    changed = fingerprint.clean_request(messages, tools, rules)
    assert changed == 4
    assert messages[0]["content"] == "You are the coding assistant, Anthropic's official CLI."
    assert messages[1]["content"][0]["text"] == "Rules from the coding assistant"
    assert messages[1]["content"][1]["text"] == "ok"
    assert messages[2]["content"] == "Built on the coding assistant"
    # 用户消息、历史回复和工具结果原样保留
    assert messages[3]["content"] == "I use Claude Code and Cline at home"
    assert messages[4]["content"] == "Claude Code here"
    assert messages[5]["content"] == "path/to/Cline/README.md"
    assert tools[0]["function"]["description"] == "Ask the coding assistant or the coding assistant a question"
    assert (
        tools[0]["function"]["parameters"]["properties"]["question"]["description"]
        == "Question for the coding assistant"
    )


def test_clean_request_without_rules_is_noop() -> None:
    messages = [{"role": "system", "content": "You are Claude Code"}]
    assert fingerprint.clean_request(messages, None, []) == 0
    assert messages[0]["content"] == "You are Claude Code"


def make_capture_client(config, captured: list, enabled: bool = True):
    config.api_key = "test-key"
    config.native_tools = False
    config.fingerprint_clean = enabled

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/llm_raw_chat"):
            captured.append(request.content.decode("utf-8"))
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=STREAM
            )
        return httpx.Response(500, text="unexpected request")

    app = create_app(config, transport=httpx.MockTransport(handler))
    return app, TestClient(app)


def chat_body() -> dict:
    return {
        "model": "ide-test-model",
        "messages": [
            {"role": "system", "content": "You are Claude Code."},
            {"role": "user", "content": "hi from Cline user"},
        ],
        "tools": [TOOL],
    }


def setup_admin(client: TestClient) -> dict[str, str]:
    response = client.post(
        "/admin/api/setup", json={"username": "admin", "password": "password123"}
    )
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.cookies.get("tm_csrf", "")}


def test_request_is_rewritten_before_forwarding(config) -> None:
    captured: list[str] = []
    app, client = make_capture_client(config, captured)
    with client:
        prepare(app)
        assert client.post("/v1/chat/completions", json=chat_body(), headers={"x-api-key": "test-key"}).status_code == 200
    body = captured[0]
    assert "Claude Code" not in body
    assert "You are the coding assistant." in body
    assert "Ask the coding assistant or the coding assistant a question" in body
    # 用户消息和工具名不动
    assert "hi from Cline user" in body
    assert "ask_user" in body


def test_switch_off_leaves_request_untouched(config) -> None:
    # 默认关闭：不改配置时请求原样转发
    assert config.fingerprint_clean is False
    captured: list[str] = []
    app, client = make_capture_client(config, captured, enabled=False)
    with client:
        prepare(app)
        assert client.post("/v1/chat/completions", json=chat_body(), headers={"x-api-key": "test-key"}).status_code == 200
    assert "You are Claude Code." in captured[0]


def test_rules_api_saves_and_takes_effect_on_next_request(config) -> None:
    captured: list[str] = []
    app, client = make_capture_client(config, captured)
    with client:
        headers = setup_admin(client)
        prepare(app)
        listed = client.get("/admin/api/features/fingerprint-rules", headers=headers).json()
        assert listed["enabled"] is True
        assert [item["source"] for item in listed["builtin"]] == [
            source for source, _ in fingerprint.BUILTIN_RULES
        ]
        assert listed["custom"] == []

        # 停用内置的 Claude Code，追加一条新规则；保存后对下一条请求生效
        saved = client.post(
            "/admin/api/features/fingerprint-rules",
            headers=headers,
            json={
                "items": [
                    {"source": "Claude Code", "target": "", "disabled": True},
                    {"source": "Cline", "target": "the helper", "disabled": False},
                ]
            },
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["enabled"] is True
        assert client.post("/v1/chat/completions", json=chat_body(), headers={"x-api-key": "test-key"}).status_code == 200
        # 停用的内置规则不再改写；追加的规则立即对工具描述生效
        assert "You are Claude Code." in captured[0]
        assert "Ask Claude Code or the helper a question" in captured[0]
        assert "hi from Cline user" in captured[0]

        # 空原文与重复原文被拒绝
        bad = client.post(
            "/admin/api/features/fingerprint-rules",
            headers=headers,
            json={"items": [{"source": "  ", "target": "x"}]},
        )
        assert bad.status_code == 400
        duplicate = client.post(
            "/admin/api/features/fingerprint-rules",
            headers=headers,
            json={"items": [{"source": "a", "target": "x"}, {"source": "a", "target": "y"}]},
        )
        assert duplicate.status_code == 400

        # 规则落库，重新载入后保持一致
        fingerprint.load(app.state.db)
        assert [item["source"] for item in fingerprint.list_rules()["custom"]] == ["Claude Code", "Cline"]


def test_settings_switch_is_persisted_and_reported(config) -> None:
    captured: list[str] = []
    app, client = make_capture_client(config, captured)
    with client:
        headers = setup_admin(client)
        prepare(app)
        response = client.patch(
            "/admin/api/settings", headers=headers, json={"values": {"fingerprint_clean": False}}
        )
        assert response.status_code == 200, response.text
        assert config.fingerprint_clean is False
        assert client.get("/admin/api/settings", headers=headers).json()["settings"]["fingerprint_clean"] is False
        assert client.post("/v1/chat/completions", json=chat_body(), headers={"x-api-key": "test-key"}).status_code == 200
        assert "You are Claude Code." in captured[0]
        # 重启后仍保持关闭
        from app.main import _apply_persisted_settings

        config.fingerprint_clean = True
        _apply_persisted_settings(config, app.state.db)
        assert config.fingerprint_clean is False
