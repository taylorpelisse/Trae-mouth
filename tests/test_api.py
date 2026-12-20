from __future__ import annotations

import io
import json
import time
import zipfile

import httpx
from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import auth_payload, make_jwt


def make_client(config):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(500, text="upstream disabled in tests")
    )
    app = create_app(config, transport=transport)
    return TestClient(app)


def setup_admin(client: TestClient) -> dict[str, str]:
    response = client.post(
        "/admin/api/setup",
        json={"username": "admin", "password": "password123"},
    )
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.cookies.get("tm_csrf", "")}


def test_account_list_reports_detached_models(config) -> None:
    """被上游摘除的模型要在账号列表里标出来，账号本身仍是正常状态。"""

    from app.api import openai_routes

    openai_routes.MODEL_DETACHED.clear()
    client = make_client(config)
    try:
        with client:
            headers = setup_admin(client)
            token = make_jwt({"data": {"id": "detached-1"}, "exp": 4102444800})
            account = client.post(
                "/admin/api/accounts/import/manual",
                json={"token": token},
                headers=headers,
            ).json()["account"]
            openai_routes.note_model_detached(account["id"], "ide-minimax-m4")

            rows = client.get("/admin/api/accounts", headers=headers).json()["accounts"]
            row = next(item for item in rows if item["id"] == account["id"])
            assert row["status"] == "active"
            assert row["detached_models"] == ["ide-minimax-m4"]

            # 到期后不再展示，也不再影响选号
            openai_routes.MODEL_DETACHED[(account["id"], "ide-minimax-m4")] = (
                time.time() - 1
            )
            rows = client.get("/admin/api/accounts", headers=headers).json()["accounts"]
            row = next(item for item in rows if item["id"] == account["id"])
            assert row["detached_models"] == []
    finally:
        openai_routes.MODEL_DETACHED.clear()


def test_setup_login_csrf(config) -> None:
    client = make_client(config)
    with client:
        page = client.get("/admin")
        assert 'id="root"' in page.text
        assert client.get("/admin/api/status").json()["initialized"] is False
        headers = setup_admin(client)
        assert client.get("/admin/api/status").json()["initialized"] is True
        me = client.get("/admin/api/me")
        assert me.json()["username"] == "admin"
        missing = client.post("/admin/api/accounts/import/code", json={})
        assert missing.status_code == 403
        ok = client.post(
            "/admin/api/accounts/import/code", json={}, headers=headers
        )
        assert ok.status_code == 200
        code = ok.json()["code"]
        assert code.startswith("tmimp_")
        check = client.post(
            "/public/accounts/import/check", json={"import_code": code}
        )
        assert check.status_code == 200
        assert check.json()["expires_at"] > 0
        invalid = client.post(
            "/public/accounts/import/check", json={"import_code": "1"}
        )
        assert invalid.status_code == 403
        oneclick = client.get(f"/public/helper/oneclick.bat?code={code}")
        assert oneclick.status_code == 200
        assert b"certutil -decode" in oneclick.content
        assert code.encode() in oneclick.content
        assert (
            client.get("/public/helper/oneclick.bat?code=bad").status_code == 403
        )


def test_token_refresh_switch(config) -> None:
    client = make_client(config)
    with client:
        headers = setup_admin(client)
        assert config.token_refresh_enabled is True
        assert client.app.state.refresher.enabled is True
        assert (
            client.get("/admin/api/settings").json()["settings"]["token_refresh_enabled"]
            is True
        )

        res = client.patch(
            "/admin/api/settings",
            json={"values": {"token_refresh_enabled": False}},
            headers=headers,
        )
        assert res.status_code == 200, res.text
        assert config.token_refresh_enabled is False
        assert client.app.state.refresher.enabled is False
        assert (
            client.app.state.db.get_setting("config:token_refresh_enabled")
            == "false"
        )
        assert (
            client.get("/admin/api/settings").json()["settings"]["token_refresh_enabled"]
            is False
        )

        # 关闭后续期直接跳过，不发上游请求
        token = make_jwt({"data": {"id": "user-refresh-switch"}, "exp": 4102444800})
        account = client.post(
            "/admin/api/accounts/import/manual",
            json={"token": token},
            headers=headers,
        ).json()["account"]
        result = client.post(
            f"/admin/api/accounts/{account['id']}/refresh", headers=headers
        ).json()
        assert result["ok"] is True
        assert result["skipped"] is True
        assert result["message"] == "token refresh disabled"


def test_admin_api_blocks_unauthenticated(config) -> None:
    client = make_client(config)
    with client:
        for path in (
            "/admin/api/accounts",
            "/admin/api/settings",
            "/admin/api/events",
            "/admin/api/keys",
        ):
            assert client.get(path).status_code == 401
        # 公开接口只回答是否已初始化，不带版本号
        status = client.get("/admin/api/status")
        assert status.status_code == 200
        assert set(status.json()) == {"initialized"}
        # 非本机访问健康检查和指标一律 404
        assert client.get("/healthz").status_code == 404
        assert client.get("/metrics").status_code == 404


def test_client_ip_ignores_spoofed_forwarded_prefix() -> None:
    from types import SimpleNamespace

    from app.security import client_ip

    request = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={
            "x-forwarded-for": "1.2.3.4, 5.6.7.8",
            "x-real-ip": "9.9.9.9",
        },
    )
    # 优先信代理写入的 X-Real-IP，没有时取 XFF 最后一跳，绝不信客户端伪造的前缀
    assert client_ip(request, True) == "9.9.9.9"
    del request.headers["x-real-ip"]
    assert client_ip(request, True) == "5.6.7.8"
    assert client_ip(request, False) == "127.0.0.1"


def test_remote_setup_requires_admin_password(config) -> None:
    config.host = "0.0.0.0"
    client = make_client(config)
    with client:
        response = client.post(
            "/admin/api/setup",
            json={"username": "admin", "password": "password123"},
        )
        assert response.status_code == 403, response.text


def test_change_password(config) -> None:
    client = make_client(config)
    with client:
        headers = setup_admin(client)
        wrong = client.post(
            "/admin/api/password",
            json={"current_password": "wrong", "new_password": "newpassword123"},
            headers=headers,
        )
        assert wrong.status_code == 400
        changed = client.post(
            "/admin/api/password",
            json={
                "current_password": "password123",
                "new_password": "newpassword123",
            },
            headers=headers,
        )
        assert changed.status_code == 200
        # 改密后旧会话立即失效
        assert client.get("/admin/api/me").status_code == 401
        client.post("/admin/api/logout", json={}, headers=headers)
        old_login = client.post(
            "/admin/api/login",
            json={"username": "admin", "password": "password123"},
        )
        assert old_login.status_code == 401
        new_login = client.post(
            "/admin/api/login",
            json={"username": "admin", "password": "newpassword123"},
        )
        assert new_login.status_code == 200


def test_import_puts_account_in_selected_pool(config) -> None:
    client = make_client(config)
    with client:
        headers = setup_admin(client)
        pool = client.post(
            "/admin/api/pools", headers=headers, json={"name": "新池"}
        ).json()["pool"]
        # 空名字不行；重名也不行，改名同样查重
        assert (
            client.post("/admin/api/pools", headers=headers, json={"name": "  "}).status_code
            == 400
        )
        other = client.post(
            "/admin/api/pools", headers=headers, json={"name": "另一个池"}
        ).json()["pool"]
        assert (
            client.patch(
                f"/admin/api/pools/{other['id']}", headers=headers, json={"name": "新池"}
            ).status_code
            == 400
        )
        renamed = client.patch(
            f"/admin/api/pools/{pool['id']}", headers=headers, json={"name": "改名后的池"}
        )
        assert renamed.json()["pool"]["name"] == "改名后的池"

        # 手动导入：不存在的池直接拒绝；选了池就进池
        token = make_jwt({"data": {"id": "manual-2"}, "exp": 4102444800})
        missing = client.post(
            "/admin/api/accounts/import/manual",
            json={"token": token, "pool_id": "pool_missing"},
            headers=headers,
        )
        assert missing.status_code == 404
        manual = client.post(
            "/admin/api/accounts/import/manual",
            json={"token": token, "pool_id": pool["id"]},
            headers=headers,
        ).json()["account"]
        assert manual["pool_id"] == pool["id"]

        # 登录助手：池记在导入码上，用它进来的账号直接进池
        bad_code = client.post(
            "/admin/api/accounts/import/code",
            json={"pool_id": "pool_missing"},
            headers=headers,
        )
        assert bad_code.status_code == 404
        code = client.post(
            "/admin/api/accounts/import/code",
            json={"pool_id": pool["id"]},
            headers=headers,
        ).json()["code"]
        assert client.app.state.accounts.import_code_pool(code) == pool["id"]
        _, storage = auth_payload(user_id="public-2", username="public-user")
        imported = client.post(
            "/public/accounts/import/storage",
            json={
                "import_code": code,
                "encrypted_value": storage["iCubeAuthInfo://icube.cloudide"],
                "server_data": storage["iCubeServerData://icube.cloudide"],
            },
        ).json()["account"]
        assert imported["pool_id"] == pool["id"]

        # 不选池的导入码：账号留在未分组
        plain_code = client.post(
            "/admin/api/accounts/import/code", json={}, headers=headers
        ).json()["code"]
        _, storage = auth_payload(user_id="public-3", username="public-user")
        plain = client.post(
            "/public/accounts/import/storage",
            json={
                "import_code": plain_code,
                "encrypted_value": storage["iCubeAuthInfo://icube.cloudide"],
                "server_data": storage["iCubeServerData://icube.cloudide"],
            },
        ).json()["account"]
        assert plain["pool_id"] == ""

        # 把已入池的账号移回未分组
        moved = client.patch(
            f"/admin/api/accounts/{manual['id']}", headers=headers, json={"pool_id": ""}
        )
        assert moved.json()["account"]["pool_id"] == ""


def test_manual_and_public_storage_import(config) -> None:
    client = make_client(config)
    with client:
        headers = setup_admin(client)
        token = make_jwt({"data": {"id": "manual-1"}, "exp": 4102444800})
        response = client.post(
            "/admin/api/accounts/import/manual",
            json={"token": token, "label": "手动账号"},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        account = response.json()["account"]
        assert account["user_id"] == "manual-1"
        assert account["label"] == "手动账号"
        assert account["last_refreshed_at"] is None

        code_response = client.post(
            "/admin/api/accounts/import/code", json={}, headers=headers
        )
        code = code_response.json()["code"]
        _, storage = auth_payload(user_id="public-1", username="public-user")
        response = client.post(
            "/public/accounts/import/storage",
            json={
                "import_code": code,
                "encrypted_value": storage["iCubeAuthInfo://icube.cloudide"],
                "server_data": storage["iCubeServerData://icube.cloudide"],
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["account"]["user_id"] == "public-1"
        assert response.json()["account"]["plan"] == "Pro"
        # Code is single-use.
        again = client.post(
            "/public/accounts/import/storage",
            json={
                "import_code": code,
                "encrypted_value": storage["iCubeAuthInfo://icube.cloudide"],
            },
        )
        assert again.status_code == 403
        accounts = client.get("/admin/api/accounts", headers=headers).json()["accounts"]
        assert {row["user_id"] for row in accounts} == {"manual-1", "public-1"}
        assert all("token" not in row for row in accounts)


def test_public_oauth_import(config) -> None:
    client = make_client(config)
    with client:
        headers = setup_admin(client)
        code = client.post(
            "/admin/api/accounts/import/code", json={}, headers=headers
        ).json()["code"]
        token = make_jwt({"data": {"id": "oauth-1"}, "exp": 4102444800})
        callback = {
            "userJwt": json.dumps(
                {
                    "Token": token,
                    "RefreshToken": "oauth-refresh",
                    "TokenExpireAt": "2099-01-01T00:00:00.000Z",
                    "ClientID": "ono9krqynydwx5",
                }
            ),
            "userInfo": json.dumps(
                {
                    "UserID": "oauth-1",
                    "ScreenName": "OAuth User",
                    "AvatarUrl": "https://example.invalid/a.png",
                }
            ),
            "login_trace_id": "trace-1",
        }
        response = client.post(
            "/public/accounts/import/oauth",
            json={
                "import_code": code,
                "callback": callback,
                "device": {
                    "machine_id": "a" * 32,
                    "device_id": "1234567890123456789",
                    "brand": "83DG",
                    "cpu": "AMD",
                    "device_type": "windows",
                    "os_version": "Windows 11 Pro",
                    "app_version": "0.1.7",
                    "ide_version": "3.4.4",
                    "ide_version_code": "20260212",
                },
                "login_trace_id": "trace-1",
            },
        )
        assert response.status_code == 200, response.text
        account = response.json()["account"]
        assert account["user_id"] == "oauth-1"
        assert account["username"] == "OAuth User"
        assert account["has_refresh_token"] is True
        detail = client.get(f"/admin/api/accounts/{account['id']}", headers=headers)
        device = detail.json()["device"]
        # 账号鉴权统一使用每账号独立模拟设备，不再沿用客户端上报的设备档案
        assert device["machine_id"] != "a" * 32
        assert len(device["machine_id"]) == 64
        assert device["device_id"].isdigit()
        assert device["device_name"] and device["device_model"]


def test_helper_bundle_and_code_validation(config) -> None:
    client = make_client(config)
    with client:
        headers = setup_admin(client)
        code = client.post(
            "/admin/api/accounts/import/code", json={}, headers=headers
        ).json()["code"]
        response = client.get(f"/public/helper/bundle?code={code}")
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
            names = set(zf.namelist())
            assert {"start_login.bat", "login_helper.py", "README.txt"} <= names
            bat = zf.read("start_login.bat").decode("utf-8")
            assert code in bat
        assert client.get("/public/helper/bundle?code=bad").status_code == 403


def test_account_actions(config) -> None:
    client = make_client(config)
    with client:
        headers = setup_admin(client)
        token = make_jwt({"data": {"id": "actions-1"}, "exp": 4102444800})
        account = client.post(
            "/admin/api/accounts/import/manual",
            json={"token": token},
            headers=headers,
        ).json()["account"]
        account_id = account["id"]
        assert client.post(
            f"/admin/api/accounts/{account_id}/disable", json={}, headers=headers
        ).json()["account"]["status"] == "disabled"
        assert client.post(
            f"/admin/api/accounts/{account_id}/enable", json={}, headers=headers
        ).json()["account"]["status"] == "active"
        patched = client.patch(
            f"/admin/api/accounts/{account_id}",
            json={"label": "新备注", "concurrency_limit": 5},
            headers=headers,
        )
        assert patched.json()["account"]["label"] == "新备注"
        assert patched.json()["account"]["concurrency_limit"] == 5
        events = client.get(
            f"/admin/api/accounts/{account_id}/events", headers=headers
        ).json()["events"]
        assert any(event["event"] == "account_imported" for event in events)
        assert client.delete(
            f"/admin/api/accounts/{account_id}", headers=headers
        ).status_code == 200


def test_device_status_and_register_endpoints(config) -> None:
    client = make_client(config)
    with client:
        headers = setup_admin(client)
        token = make_jwt({"data": {"id": "device-user"}, "exp": 4102444800})
        imported = client.post(
            "/admin/api/accounts/import/manual",
            json={"token": token},
            headers=headers,
        )
        assert imported.status_code == 200, imported.text
        account_id = imported.json()["account"]["id"]

        # 手动导入后立刻注册模拟设备，状态接口应显示已注册。
        status = client.get("/admin/api/accounts/device-status", headers=headers)
        assert status.status_code == 200, status.text
        payload = status.json()
        row = next(
            item for item in payload["accounts"] if item["account_id"] == account_id
        )
        assert row["device_status"] == "registered"
        assert payload["summary"]["registered"] >= 1

        # 旧数据缺少注册标记时显示未确认，标记 0 显示未注册。
        db = client.app.state.db
        db.set_setting(f"device:registered:{account_id}", "")
        payload = client.get(
            "/admin/api/accounts/device-status", headers=headers
        ).json()
        row = next(
            item for item in payload["accounts"] if item["account_id"] == account_id
        )
        assert row["device_status"] == "unknown"
        db.set_setting(f"device:registered:{account_id}", "0")
        payload = client.get(
            "/admin/api/accounts/device-status", headers=headers
        ).json()
        row = next(
            item for item in payload["accounts"] if item["account_id"] == account_id
        )
        assert row["device_status"] == "unregistered"

        registered = client.post(
            "/admin/api/accounts/register-devices",
            json={"account_ids": [account_id]},
            headers=headers,
        )
        assert registered.status_code == 200, registered.text
        result = registered.json()["results"][0]
        assert result["ok"] is True
        assert result["device_status"] == "registered"
        payload = client.get(
            "/admin/api/accounts/device-status", headers=headers
        ).json()
        row = next(
            item for item in payload["accounts"] if item["account_id"] == account_id
        )
        assert row["device_status"] == "registered"

        # 访问令牌即使带 admin scope，也不能调用改设备的高危接口。
        minted = client.post(
            "/admin/api/access-tokens",
            json={"name": "admin-device", "scope": "admin"},
            headers=headers,
        )
        assert minted.status_code == 200, minted.text
        blocked = client.post(
            "/admin/api/accounts/register-devices",
            json={"account_ids": [account_id]},
            headers={"Authorization": f"Bearer {minted.json()['token']}"},
        )
        assert blocked.status_code == 403
