from __future__ import annotations

import pytest

from app.accounts import importer


def _flat_item(**overrides):
    item = {
        "type": "oauth",
        "access": "header.payload.signature",
        "refresh": "refresh-token-1",
        "expires": 1798876128006,
        "accountId": "用户100001",
        "uid": "1000000000000001",
        "clientId": "en1oxy7wnw8j9n",
        "deviceId": "8612345678901234",
        "machineId": "5c" * 16,
        "devicePublicKey": "-----BEGIN PUBLIC KEY-----\nTEST\n-----END PUBLIC KEY-----",
        "devicePrivateKey": "-----BEGIN PRIVATE KEY-----\nTEST\n-----END PRIVATE KEY-----",
        "deviceBrand": "Lenovo Legion R9000P 2023_R9000P",
        "deviceCPU": "AMD",
        "osInfo": "Windows",
        "osVersion": "10.0.22631",
        "osVersionName": "Windows 11 Pro",
        "host": "https://api.trae.cn",
        "authHost": "https://api.trae.cn",
        "loginType": "web_session",
        "cookies": [{"name": "sessionid", "value": "ignored"}],
    }
    item.update(overrides)
    return item


def test_parse_flat_account_fields() -> None:
    account, real_device = importer.parse_flat_account(_flat_item())
    assert real_device is True
    assert account.profile.user_id == "1000000000000001"
    assert account.profile.username == "用户100001"
    assert account.profile.host == "https://api.trae.cn"
    assert account.profile.client_id == "en1oxy7wnw8j9n"
    assert account.profile.source == "json_import"
    assert account.tokens.token == "header.payload.signature"
    assert account.tokens.refresh_token == "refresh-token-1"
    assert account.tokens.token_expires_at == 1798876128
    assert account.device.machine_id == "5c" * 16
    assert account.device.device_id == "8612345678901234"
    assert account.device.device_model == "Lenovo Legion R9000P 2023_R9000P"
    assert account.device.os_name == "windows"
    assert account.device.os_version == "Windows 11 Pro"
    assert account.device.os_release == "10.0.22631"
    assert account.device.public_key == "-----BEGIN PUBLIC KEY-----\nTEST\n-----END PUBLIC KEY-----"
    assert account.device.private_key_pem == "-----BEGIN PRIVATE KEY-----\nTEST\n-----END PRIVATE KEY-----"


def test_parse_flat_account_without_device_keys() -> None:
    account, real_device = importer.parse_flat_account(
        _flat_item(devicePublicKey="", devicePrivateKey="")
    )
    assert real_device is False
    assert account.device.public_key
    assert account.device.private_key_pem


def test_parse_flat_account_validation() -> None:
    with pytest.raises(importer.ImportError_, match="access token"):
        importer.parse_flat_account(_flat_item(access=""))
    with pytest.raises(importer.ImportError_, match="用户 ID"):
        importer.parse_flat_account(_flat_item(uid=""))
    with pytest.raises(importer.ImportError_):
        importer.parse_flat_account("not-an-object")  # type: ignore[arg-type]


def test_flat_import_accounts_shapes() -> None:
    assert importer.flat_import_accounts({"accounts": [_flat_item()]})
    assert importer.flat_import_accounts([_flat_item()])
    with pytest.raises(importer.ImportError_):
        importer.flat_import_accounts({"accounts": []})
    with pytest.raises(importer.ImportError_):
        importer.flat_import_accounts({"accounts": "nope"})
    with pytest.raises(importer.ImportError_):
        importer.flat_import_accounts(123)


def test_admin_json_import_batch_and_partial_failure(config) -> None:
    from tests.test_api import make_client as make_admin_client, setup_admin

    client = make_admin_client(config)
    with client:
        headers = setup_admin(client)
        payload = {
            "accounts": [
                _flat_item(uid="1000000000000001", accountId="用户100001"),
                _flat_item(uid="1000000000000002", accountId="用户100002", access="tok-2"),
                _flat_item(uid="", access=""),
            ]
        }
        created = client.post(
            "/admin/api/accounts/import/json", json=payload, headers=headers
        )
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["created"] == 2
        assert body["updated"] == 0
        assert len(body["failed"]) == 1
        assert body["failed"][0]["index"] == 3

        names = {
            item["username"]
            for item in client.get("/admin/api/accounts", headers=headers).json()[
                "accounts"
            ]
        }
        assert {"用户100001", "用户100002"} <= names

        # 重复导入走更新，不新增
        again = client.post(
            "/admin/api/accounts/import/json",
            json={"accounts": payload["accounts"][:2]},
            headers=headers,
        ).json()
        assert again["created"] == 0
        assert again["updated"] == 2

        empty = client.post(
            "/admin/api/accounts/import/json",
            json={"accounts": []},
            headers=headers,
        )
        assert empty.status_code == 400


def test_admin_export_accounts_and_optional_disable(config) -> None:
    from tests.test_api import make_client as make_admin_client, setup_admin

    client = make_admin_client(config)
    with client:
        headers = setup_admin(client)
        created = client.post(
            "/admin/api/accounts/import/json",
            json={"accounts": [_flat_item()]},
            headers=headers,
        )
        assert created.status_code == 200, created.text
        account_id = created.json()["accounts"][0]["id"]

        exported = client.post(
            "/admin/api/accounts/export",
            json={"account_ids": [account_id]},
            headers=headers,
        )
        assert exported.status_code == 200, exported.text
        body = exported.json()
        assert body["exported"] == 1
        assert body["disabled"] == 0
        assert body["filename"].startswith("trae-mouth-accounts-")
        item = body["accounts"][0]
        assert item["access"] == "header.payload.signature"
        assert item["refresh"] == "refresh-token-1"
        assert item["uid"] == "1000000000000001"
        assert item["accountId"] == "用户100001"
        assert item["clientId"] == "en1oxy7wnw8j9n"
        assert item["expires"] == 1798876128000
        assert item["deviceId"] == "8612345678901234"
        assert item["machineId"] == "5c" * 16
        assert item["devicePrivateKey"].startswith("-----BEGIN PRIVATE KEY-----")
        assert item["host"] == "https://api.trae.cn"
        # 导出格式必须能原样再导入
        account, real_device = importer.parse_flat_account(item)
        assert real_device is True
        assert account.tokens.token == "header.payload.signature"
        assert account.device.device_id == "8612345678901234"

        disabled = client.post(
            "/admin/api/accounts/export",
            json={"account_ids": [account_id], "disable": True},
            headers=headers,
        )
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["disabled"] == 1
        listed = client.get("/admin/api/accounts", headers=headers).json()["accounts"]
        record = next(row for row in listed if row["id"] == account_id)
        assert record["status"] == "disabled"

        assert (
            client.post(
                "/admin/api/accounts/export",
                json={"account_ids": []},
                headers=headers,
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/admin/api/accounts/export",
                json={"account_ids": ["missing"]},
                headers=headers,
            ).status_code
            == 404
        )
