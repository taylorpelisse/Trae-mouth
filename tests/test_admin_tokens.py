"""管理面访问令牌与 WorkBuddy/Tangerine 兼容的 /api/keys。"""

from __future__ import annotations

import httpx
from fastapi.testclient import TestClient

from app.main import create_app
from tests.test_api import setup_admin


def _client(config) -> TestClient:
    app = create_app(
        config,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(500, text="upstream disabled in tests")
        ),
    )
    return TestClient(app)


def _mint(client: TestClient, headers: dict[str, str], scope: str) -> str:
    response = client.post(
        "/admin/api/access-tokens",
        json={"name": f"test-{scope}", "scope": scope},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()["token"]


def test_access_token_scopes_and_management_boundary(config) -> None:
    client = _client(config)
    with client:
        headers = setup_admin(client)
        readonly = _mint(client, headers, "readonly")
        admin_token = _mint(client, headers, "admin")

        listed = client.get("/admin/api/access-tokens", headers=headers).json()
        assert listed["ok"] is True
        assert all("token" not in item and "token_hash" not in item for item in listed["items"])

        client.cookies.clear()
        ro_headers = {"Authorization": f"Bearer {readonly}"}
        admin_headers = {"Authorization": f"Bearer {admin_token}"}

        assert client.get("/admin/api/accounts", headers=ro_headers).status_code == 200
        assert (
            client.post(
                "/admin/api/features/model-aliases",
                json={"items": []},
                headers=ro_headers,
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/admin/api/features/model-aliases",
                json={"items": []},
                headers=admin_headers,
            ).status_code
            == 200
        )

        # 令牌管理、下游 Key 管理、高危接口都不接受管理面 token。
        assert client.get("/admin/api/access-tokens", headers=admin_headers).status_code == 403
        assert (
            client.post(
                "/admin/api/keys",
                json={"name": "blocked"},
                headers=admin_headers,
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/admin/api/accounts/export",
                json={"account_ids": []},
                headers=admin_headers,
            ).status_code
            == 403
        )
        assert (
            client.post("/admin/api/logs/clear", headers=admin_headers).status_code
            == 403
        )
        assert (
            client.delete("/admin/api/logs", headers=admin_headers).status_code
            == 403
        )

        assert (
            client.get(
                "/admin/api/accounts",
                headers={"Authorization": "Bearer tma_invalid"},
            ).status_code
            == 401
        )


def test_tangerine_compatible_keys_api(config) -> None:
    client = _client(config)
    with client:
        headers = setup_admin(client)
        admin_token = _mint(client, headers, "admin")
        readonly = _mint(client, headers, "readonly")
        client.cookies.clear()

        admin_headers = {"Authorization": f"Bearer {admin_token}"}
        created = client.post(
            "/api/keys",
            json={
                "name": "Orange api model",
                "expires_at": 0,
                "max_ips": 0,
                "quota_credit": 0,
            },
            headers=admin_headers,
        )
        assert created.status_code == 200, created.text
        payload = created.json()
        assert isinstance(payload["id"], int)
        assert payload["key"].startswith("tm_")

        items = client.get("/api/keys", headers=admin_headers)
        assert items.status_code == 200
        assert any(item["id"] == payload["id"] for item in items.json())

        patched = client.patch(
            f"/api/keys/{payload['id']}",
            json={"expires_at": 4102444800},
            headers=admin_headers,
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["expires_at"] == 4102444800

        assert (
            client.get(
                "/api/keys",
                headers={"Authorization": f"Bearer {readonly}"},
            ).status_code
            == 403
        )
        assert client.get("/api/keys").status_code == 401

        deleted = client.delete(
            f"/api/keys/{payload['id']}", headers=admin_headers
        )
        assert deleted.status_code == 200
        assert client.delete(
            f"/api/keys/{payload['id']}", headers=admin_headers
        ).status_code == 404
