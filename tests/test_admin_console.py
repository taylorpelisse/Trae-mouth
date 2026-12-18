from __future__ import annotations

import json
import time

import httpx
from fastapi.testclient import TestClient

from app.main import _apply_persisted_settings, create_app
from tests.conftest import make_jwt
from tests.test_api import setup_admin
from tests.test_openai_api import make_client as make_chat_client, prepare, sse


def test_admin_console_read_endpoints(config) -> None:
    content = sse(
        ("output", {"response": "Hello"}),
        ("token_usage", {"prompt_tokens": 3, "completion_tokens": 4}),
        ("done", {"finish_reason": "stop"}),
    )
    seen: list[dict] = []
    app, client = make_chat_client(config, content, seen)
    with client:
        headers = setup_admin(client)
        account_id = prepare(app, client)
        app.state.accounts.update_profile(account_id, plan="Pro")
        app.state.api_keys.add_event(
            request_id="req_test",
            api_key_id="",
            account_id=account_id,
            model="test-model",
            endpoint="/v1/chat/completions",
            status=200,
            prompt_tokens=3,
            completion_tokens=4,
            total_tokens=7,
            first_token_ms=120,
            latency_ms=500,
        )

        status = client.get("/admin/api/status").json()
        assert status["initialized"] is True

        metrics = client.get("/admin/api/metrics?range=14d").json()
        assert metrics["range_days"] == 14
        assert len(metrics["trend"]) == 14
        assert metrics["usage"]["requests"] == 1
        assert metrics["usage"]["total_tokens"] == 7
        assert metrics["accounts"]["total"] >= 1

        models = client.get("/admin/api/models").json()
        assert models["models"]
        assert models["models"][0]["id"] == "ide-test-model"
        assert "ide" in models["models"][0]["channels"]

        logs = client.get("/admin/api/logs?range=30d&limit=10").json()
        assert logs["items"][0]["model"] == "test-model"
        assert logs["items"][0]["total_tokens"] == 7
        assert logs["items"][0]["account_label"]

        # 下游按 X-Request-Id 回查单条请求的用量（缓存命中事后对账）
        filtered = client.get("/admin/api/logs?request_id=req_test").json()
        assert [item["request_id"] for item in filtered["items"]] == ["req_test"]
        assert client.get("/admin/api/logs?request_id=req_missing").json()["items"] == []

        instance = client.get("/admin/api/instance").json()
        assert instance["version"]
        assert instance["accounts"] >= 1

        concurrency = client.get("/admin/api/concurrency").json()
        assert account_id in concurrency["accounts"]

        settings = client.get("/admin/api/settings").json()
        assert settings["settings"]["version"]
        assert settings["settings"]["account_failover_limit"] == (
            app.state.config.account_failover_limit
        )
        assert settings["settings"]["first_token_timeout"] == (
            app.state.config.first_token_timeout
        )
        assert settings["settings"]["tool_result_max_chars"] == (
            app.state.config.tool_result_max_chars
        )
        assert settings["settings"]["history_max_chars"] == (
            app.state.config.history_max_chars
        )
        assert settings["settings"]["history_max_messages"] == (
            app.state.config.history_max_messages
        )
        assert settings["settings"]["native_retries"] == app.state.config.native_retries
        assert settings["settings"]["native_v5"] is False
        patched = client.patch(
            "/admin/api/settings",
            headers=headers,
            json={"values": {"native_v5": True}},
        )
        assert patched.status_code == 200
        assert app.state.config.native_v5 is True
        assert patched.json()["settings"]["native_v5"] is True
        patched = client.patch(
            "/admin/api/settings",
            headers=headers,
            json={"values": {"native_v5": False}},
        )
        assert patched.status_code == 200
        assert app.state.config.native_v5 is False
        patched = client.patch(
            "/admin/api/settings",
            headers=headers,
            json={"values": {"native_retries": 2}},
        )
        assert patched.status_code == 200
        assert app.state.config.native_retries == 2
        assert patched.json()["settings"]["native_retries"] == 2
        # 0 表示不重试，必须能保存回 0
        patched = client.patch(
            "/admin/api/settings",
            headers=headers,
            json={"values": {"native_retries": 0}},
        )
        assert patched.status_code == 200
        assert app.state.config.native_retries == 0
        patched = client.patch(
            "/admin/api/settings",
            headers=headers,
            json={"values": {"default_concurrency": 3}},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["changed"] == ["default_concurrency"]
        assert app.state.config.default_concurrency == 3

        # history_max_chars=0 表示按模型上下文自动计算，不能被夹成 10000
        patched = client.patch(
            "/admin/api/settings",
            headers=headers,
            json={"values": {"history_max_chars": 0}},
        )
        assert patched.status_code == 200, patched.text
        assert app.state.config.history_max_chars == 0
        assert patched.json()["settings"]["history_max_chars"] == 0
        # clamp 后的值要写回持久化，不能把原始越界值存进去
        patched = client.patch(
            "/admin/api/settings",
            headers=headers,
            json={"values": {"max_request_bytes": 100}},
        )
        assert patched.status_code == 200, patched.text
        assert app.state.config.max_request_bytes == 1024
        assert app.state.db.get_setting("config:max_request_bytes") == "1024"
        assert patched.json()["settings"]["max_request_bytes"] == 1024
        # Remote / Work 模型列表开关需要进入持久化键表
        patched = client.patch(
            "/admin/api/settings",
            headers=headers,
            json={
                "values": {
                    "models_list_remote": True,
                    "models_list_work": True,
                }
            },
        )
        assert patched.status_code == 200, patched.text
        assert app.state.db.get_setting("config:models_list_remote") == "true"
        assert app.state.db.get_setting("config:models_list_work") == "true"
        from app.main import PERSISTED_SETTING_KEYS

        assert "models_list_remote" in PERSISTED_SETTING_KEYS
        assert "models_list_work" in PERSISTED_SETTING_KEYS
        # 非法签到时刻必须在任何配置变更前拒绝
        before_timeout = app.state.config.first_token_timeout
        rejected = client.patch(
            "/admin/api/settings",
            headers=headers,
            json={
                "values": {
                    "first_token_timeout": 123,
                    "checkin_auto_time": "",
                }
            },
        )
        assert rejected.status_code == 400
        assert app.state.config.first_token_timeout == before_timeout

        patched = client.patch(
            "/admin/api/settings",
            headers=headers,
            json={
                "values": {
                    "account_failover_limit": 4,
                    "first_token_timeout": 90,
                    "tool_result_max_chars": 50000,
                    "history_max_chars": 500000,
                    "history_max_messages": 20,
                }
            },
        )
        assert patched.status_code == 200, patched.text
        assert set(patched.json()["changed"]) == {
            "account_failover_limit",
            "first_token_timeout",
            "tool_result_max_chars",
            "history_max_chars",
            "history_max_messages",
        }
        assert app.state.config.account_failover_limit == max(
            0, len(app.state.accounts.list()) - 1
        )
        assert app.state.config.first_token_timeout == 90
        assert app.state.config.tool_result_max_chars == 50000
        assert app.state.config.history_max_chars == 500000
        assert app.state.config.history_max_messages == 20

        credits = client.get("/admin/api/credits").json()
        assert credits["supported"] is True
        assert account_id in [item["account_id"] for item in credits["accounts"]]
        history = client.get("/admin/api/credits/history?range=week").json()
        assert history["series"]


def test_account_and_key_notes(config) -> None:
    client = TestClient(create_app(config, transport=httpx.MockTransport(lambda request: httpx.Response(500))))
    with client:
        headers = setup_admin(client)
        token = make_jwt({"data": {"id": "note-user"}, "exp": 4102444800})
        imported = client.post(
            "/admin/api/accounts/import/manual",
            headers=headers,
            json={"token": token, "user_id": "note-user", "label": "note-label"},
        )
        assert imported.status_code == 200, imported.text
        account_id = imported.json()["account"]["id"]
        patched = client.patch(
            f"/admin/api/accounts/{account_id}",
            headers=headers,
            json={"label": "new-label", "note": "local note"},
        )
        assert patched.status_code == 200
        assert patched.json()["account"]["label"] == "new-label"
        assert patched.json()["account"]["note"] == "local note"

        created = client.post(
            "/admin/api/keys",
            headers=headers,
            json={"name": "note-key", "note": "key note"},
        )
        assert created.status_code == 200
        key = created.json()["key"]
        assert key["note"] == "key note"
        updated = client.patch(
            f"/admin/api/keys/{key['id']}",
            headers=headers,
            json={"note": "changed note"},
        )
        assert updated.status_code == 200
        assert updated.json()["key"]["note"] == "changed note"


def test_settings_reject_non_numeric_values(config) -> None:
    client = TestClient(
        create_app(
            config,
            transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        )
    )
    with client:
        headers = setup_admin(client)
        response = client.patch(
            "/admin/api/settings",
            headers=headers,
            json={"values": {"default_concurrency": "abc"}},
        )
        assert response.status_code == 400
        assert "default_concurrency" in response.json()["detail"]

        # 校验先于应用：同一请求里的合法项也不能被部分写入
        before = client.app.state.config.first_token_timeout
        response = client.patch(
            "/admin/api/settings",
            headers=headers,
            json={
                "values": {
                    "first_token_timeout": 90,
                    "native_interval": "not-a-number",
                }
            },
        )
        assert response.status_code == 400
        assert client.app.state.config.first_token_timeout == before


def _playground_client(config, content: bytes):
    """文本通道夹具：记录上游请求的路径和授权头，用来确认没有走 /v1 接口。"""

    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "path": request.url.path,
                "authorization": request.headers.get("authorization", ""),
            }
        )
        if request.url.path.endswith("/llm_raw_chat"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=content,
            )
        return httpx.Response(500, text="unexpected request")

    app = create_app(config, transport=httpx.MockTransport(handler))
    return app, TestClient(app), seen


def test_playground_sends_with_the_chosen_account_token(config) -> None:
    """测试台直接用所选账号的令牌发上游，不经过网关的 /v1 接口。"""

    content = sse(
        ("output", {"response": "pong"}),
        ("token_usage", {"prompt_tokens": 3, "completion_tokens": 1}),
        ("done", {"finish_reason": "stop"}),
    )
    config.api_key = ""  # 没有任何 API key，测试台照样能用
    app, client, seen = _playground_client(config, content)
    with client:
        headers = setup_admin(client)
        account_id = prepare(app, client)
        response = client.post(
            "/admin/api/playground/chat",
            headers=headers,
            json={
                "model": "ide-test-model",
                "message": "ping",
                "account_id": account_id,
                "one_m": False,
                "stream": False,
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["content"] == "pong"

        # 上游收到的是这个账号自己的令牌，请求打在 llm_raw_chat 上
        assert [item["path"] for item in seen] and all(
            item["path"].endswith("/llm_raw_chat") for item in seen
        )
        secrets = app.state.accounts.get_secrets(account_id)
        assert seen[0]["authorization"] == f"Cloud-IDE-JWT {secrets.token}"


def test_playground_requires_an_account(config) -> None:
    """不带账号的测试请求直接拒绝：不知道测的是谁。"""

    app, client, seen = _playground_client(config, b"")
    with client:
        headers = setup_admin(client)
        prepare(app, client)
        response = client.post(
            "/admin/api/playground/chat",
            headers=headers,
            json={"model": "ide-test-model", "message": "ping", "one_m": False},
        )
        assert response.status_code == 400, response.text
        assert "account_id" in response.text
        assert seen == []


def test_playground_unknown_account_hits_no_upstream(config) -> None:
    """账号不存在时直接 404，不会换到别的账号上发请求。"""

    app, client, seen = _playground_client(config, b"")
    with client:
        headers = setup_admin(client)
        prepare(app, client)
        response = client.post(
            "/admin/api/playground/chat",
            headers=headers,
            json={
                "model": "ide-test-model",
                "message": "ping",
                "account_id": "missing-account",
                "one_m": False,
            },
        )
        assert response.status_code == 404, response.text
        assert seen == []


def test_playground_reports_upstream_error_code(config) -> None:
    """上游 4011 原样带回错误码，测试台据此显示归因说明。"""

    content = sse(
        ("error", {"code": 4011, "message": "exceeded the rate limit"}),
        ("done", {"finish_reason": "stop"}),
    )
    app, client, _seen = _playground_client(config, content)
    with client:
        headers = setup_admin(client)
        account_id = prepare(app, client)
        response = client.post(
            "/admin/api/playground/chat",
            headers=headers,
            json={
                "model": "ide-test-model",
                "message": "ping",
                "account_id": account_id,
                "one_m": False,
                "stream": False,
            },
        )
        assert response.status_code == 502, response.text
        assert "4011" in response.text
