from __future__ import annotations

import httpx
from fastapi.testclient import TestClient

from app.api.openai_routes import _as_uuid, _scoped_session_key
from app.main import create_app
from app.upstream import native_agent, native_v5
from tests.test_openai_api import auth, prepare


def _client(config):
    config.api_key = "test-key"
    app = create_app(
        config,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(500, text="unexpected request")
        ),
    )
    return app, TestClient(app)


def test_session_get_stop_compact_delete(config, monkeypatch) -> None:
    app, client = _client(config)
    with client:
        account_id = prepare(app, client)
        store = native_agent.NativeSessionStore(app.state.accounts.db)
        key = _as_uuid("conv-alpha")
        store.save(
            native_agent.NativeSession(
                conversation_key=key,
                conversation_id="branch-1",
                agent_run_id="run-1",
                account_id=account_id,
                pending=[
                    {"id": "call_1", "name": "get_weather", "arguments": "{}"}
                ],
                protocol="v5",
                context_id="ctx-1",
                user_message_id="m1",
                history_ids=["h1", "h2"],
                histories=[
                    {"history_id": "h1", "messages": "{}"},
                    {"history_id": "h2", "messages": "{}"},
                ],
                after_compaction=True,
            )
        )
        headers = auth(config)
        response = client.get("/v1/sessions/conv-alpha", headers=headers)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["object"] == "trae.session"
        assert body["conversation_key"] == key
        session = body["sessions"][0]
        assert session["branch_id"] == "branch-1"
        assert session["protocol"] == "v5"
        assert session["context_id"] == "ctx-1"
        assert session["pending_tools"] == ["get_weather"]
        assert session["history_id_count"] == 2
        assert session["after_compaction"] is True

        stops: list[tuple[str, str]] = []

        async def fake_stop(
            config, token, user_id, device, context_id, action="cancel", **kwargs
        ):
            stops.append((context_id, action))
            return True

        monkeypatch.setattr(native_v5, "stop_v5", fake_stop)
        response = client.post(
            "/v1/sessions/conv-alpha/stop",
            headers=headers,
            json={"action": "finish"},
        )
        assert response.status_code == 200, response.text
        result = response.json()["results"][0]
        assert result["ok"] is True
        assert result["action"] == "finish"
        assert stops == [("ctx-1", "finish")]

        compact_bodies: list[dict] = []

        async def fake_compact(config, token, user_id, device, body, **kwargs):
            compact_bodies.append(body)
            return [
                {
                    "history_id": "h2",
                    "summary": '{"summary":"sum"}',
                    "token_usage": 42,
                }
            ]

        monkeypatch.setattr(native_v5, "compact_v5", fake_compact)
        response = client.post(
            "/v1/sessions/conv-alpha/compact",
            headers=headers,
            json={"prompt": "summarize this"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["after_compaction"] is True
        assert payload["updated"][0]["history_id"] == "h2"
        assert payload["updated"][0]["token_usage"] == 42
        assert compact_bodies and compact_bodies[0]["context_id"] == "ctx-1"
        assert (
            compact_bodies[0]["prompt_source"]["input"]["user_message"][
                "messages"
            ][0]["text_content"]
            == "summarize this"
        )
        saved = store.list(key)[0]
        assert saved.histories[1]["summary"] == '{"summary":"sum"}'
        assert saved.histories[1]["token_usage"] == 42
        assert saved.after_compaction is True

        response = client.delete("/v1/sessions/conv-alpha", headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["deleted"] == 1
        assert store.list(key) == []
        assert (
            client.get("/v1/sessions/conv-alpha", headers=headers).status_code
            == 404
        )


def test_session_control_validation(config) -> None:
    app, client = _client(config)
    with client:
        prepare(app, client)
        headers = auth(config)
        assert client.get("/v1/sessions/missing", headers=headers).status_code == 404
        assert (
            client.post(
                "/v1/sessions/missing/stop",
                headers=headers,
                json={"action": "bogus"},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/v1/sessions/missing/stop",
                headers=headers,
                json={"action": "cancel"},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/v1/sessions/missing/compact", headers=headers, json={}
            ).status_code
            == 404
        )
        response = client.delete("/v1/sessions/missing", headers=headers)
        assert response.status_code == 200
        assert response.json()["deleted"] == 0


def test_explicit_session_ids_are_scoped_per_api_key(config) -> None:
    from starlette.requests import Request

    from app.api.openai_routes import ChatRequest, _conversation_key
    from tests.test_api import setup_admin

    app, client = _client(config)
    with client:
        account_id = prepare(app, client)
        admin_headers = setup_admin(client)
        key_a = client.post(
            "/admin/api/keys", headers=admin_headers, json={"name": "tenant-a"}
        ).json()
        key_b = client.post(
            "/admin/api/keys", headers=admin_headers, json={"name": "tenant-b"}
        ).json()
        explicit = "22222222-2222-4222-8222-222222222222"
        scoped_a = _scoped_session_key(explicit, key_a["key"]["id"])
        scoped_b = _scoped_session_key(explicit, key_b["key"]["id"])
        assert scoped_a != scoped_b

        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/v1/chat/completions",
                "headers": [(b"x-conversation-id", explicit.encode())],
            }
        )
        payload = ChatRequest(
            model="ide-test-model",
            messages=[{"role": "user", "content": "hi"}],
        )
        key_a_chat, explicit_flag, external = _conversation_key(
            payload, request, key_a["key"]["id"]
        )
        key_b_chat, _, _ = _conversation_key(
            payload, request, key_b["key"]["id"]
        )
        assert explicit_flag is True
        assert external == explicit
        assert key_a_chat == scoped_a
        assert key_b_chat == scoped_b
        assert key_a_chat != key_b_chat

        store = native_agent.NativeSessionStore(app.state.accounts.db)
        store.save(
            native_agent.NativeSession(
                conversation_key=scoped_a,
                conversation_id="branch-a",
                account_id=account_id,
                protocol="v5",
                context_id="ctx-a",
                history_ids=["h1"],
                histories=[{"history_id": "h1", "messages": "{}"}],
            )
        )
        headers_a = {"Authorization": f"Bearer {key_a['token']}"}
        headers_b = {"Authorization": f"Bearer {key_b['token']}"}
        allowed = client.get(f"/v1/sessions/{explicit}", headers=headers_a)
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["conversation_key"] == scoped_a
        denied = client.get(f"/v1/sessions/{explicit}", headers=headers_b)
        assert denied.status_code == 404
        deleted = client.delete(f"/v1/sessions/{explicit}", headers=headers_b)
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] == 0
        assert store.list(scoped_a)
