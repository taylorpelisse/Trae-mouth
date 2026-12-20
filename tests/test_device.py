from __future__ import annotations

import base64
import json
import time

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app.accounts import importer
from app.accounts.device_info import build_device_info, build_device_proof
from app.accounts.models import build_device, normalize_device
from app.accounts.refresher import TokenRefresher
from app.accounts.store import AccountStore
from app.db import Database
from app.security import SecretBox
from tests.conftest import auth_payload


def test_build_device_has_full_profile() -> None:
    import re

    device = build_device()
    # 官方格式：16 位数字设备号、64 位 hex 机器码、品牌前缀主机名
    assert re.fullmatch(r"[0-9]{16}", device.device_id)
    assert re.fullmatch(r"[0-9a-f]{64}", device.machine_id)
    assert re.fullmatch(r"[A-Z0-9]+-[A-Z0-9]{5}", device.device_name)
    assert device.device_model
    assert device.device_manufacturer
    assert device.cpu_brand
    assert device.cpu_count > 0
    assert device.memory >= 8 * 1024**3
    assert device.os_name == "windows"
    assert device.os_version.startswith("Windows")
    assert device.os_release.startswith("10.")
    assert device.public_key.startswith("-----BEGIN PUBLIC KEY-----")
    assert device.private_key_pem.startswith("-----BEGIN PRIVATE KEY-----")
    assert "private_key_pem" not in device.to_dict()
    assert device.to_dict()["public_key"]


def test_normalize_upgrades_legacy_device() -> None:
    legacy = {
        "machine_id": "a" * 32,
        "device_id": "1234567890123456789",
        "brand": "82WM",
        "cpu": "AMD",
        "device_type": "windows",
        "os_version": "Windows 11 Pro",
        "app_version": "0.1.7",
        "ide_version": "3.4.4",
        "ide_version_code": "20260212",
        "web_id": "123",
    }
    device = normalize_device(legacy)
    assert device.machine_id == "a" * 32
    assert device.device_id == "1234567890123456789"
    assert device.device_model == "82WM"
    assert device.device_name
    assert device.cpu_brand
    assert device.memory > 0
    assert device.public_key
    assert device.private_key_pem


def test_device_info_shape() -> None:
    device = build_device()
    info = build_device_info(device)
    assert info["DeviceID"] == device.device_id
    assert info["MachineID"] == device.machine_id
    assert info["PlatformCode"] == "IDE_PC"
    assert info["DeviceType"] == "PC"
    assert info["DeviceName"] == device.device_name
    assert info["DeviceModel"] == device.device_model
    assert info["DeviceBrand"] == device.device_manufacturer
    assert info["DeviceCPU"] == device.cpu_brand
    assert info["OSInfo"] == "windows"
    assert info["OSVersion"] == device.os_version
    assert info["DevicePublicKey"] == device.public_key


def test_import_from_callback_auth_code_pkce() -> None:
    from app.accounts import oauth
    from tests.conftest import make_jwt

    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/trae/api/v3/oauth/ExchangeToken"
        seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "Result": {
                    "Token": make_jwt(
                        {"data": {"id": "pkce-1"}, "exp": 4102444800}
                    ),
                    "RefreshToken": "pkce-refresh",
                    "TokenExpireAt": "2099-01-01T00:00:00.000Z",
                    "RefreshExpireAt": "2099-06-01T00:00:00.000Z",
                    "ClientID": "en1oxy7wnw8j9n",
                    "UserID": "pkce-1",
                    "UserInfo": {
                        "UserID": "pkce-1",
                        "ScreenName": "PKCE User",
                    },
                }
            },
        )

    account = oauth.import_from_callback(
        {
            "authCodeInfo": json.dumps({"AuthCode": "code-1"}),
            "codeVerifier": "verifier-1",
            "userInfo": json.dumps({"UserID": "pkce-1"}),
            "login_trace_id": "trace-1",
        },
        default_client_id="en1oxy7wnw8j9n",
        transport=httpx.MockTransport(handler),
    )
    assert len(seen) == 1
    payload = seen[0]
    assert payload["ClientID"] == "en1oxy7wnw8j9n"
    assert payload["AuthCode"] == "code-1"
    assert payload["CodeVerifier"] == "verifier-1"
    assert payload["IDEVersion"] == "3.4.38"
    assert payload["DeviceInfo"]["DeviceID"]
    assert account.profile.user_id == "pkce-1"
    assert account.profile.username == "PKCE User"
    assert account.profile.client_id == "en1oxy7wnw8j9n"
    assert account.tokens.refresh_token == "pkce-refresh"


def test_device_proof_verifies() -> None:
    device = build_device()
    path = "/trae/api/v3/oauth/ExchangeToken"
    proof = build_device_proof(
        "POST", path, "client-1", "refresh-1", device.private_key_pem
    )
    message = "\n".join(
        [
            "POST",
            path,
            "client-1",
            "refresh-1",
            str(proof["Timestamp"]),
            proof["Nonce"],
        ]
    )
    public_key = serialization.load_pem_public_key(device.public_key.encode("ascii"))
    public_key.verify(
        base64.b64decode(proof["Signature"]),
        message.encode("utf-8"),
        ec.ECDSA(hashes.SHA256()),
    )


def test_store_roundtrip_device_and_key(tmp_path) -> None:
    db = Database(tmp_path / "device.db")
    db.migrate()
    store = AccountStore(db, SecretBox(b"d" * 32))
    _, storage = auth_payload()
    record, _ = store.add_imported(importer.import_from_storage(storage))
    device = store.get_device(record.id)
    assert device is not None
    assert device.device_name
    assert device.device_model
    assert device.public_key
    private_key = store.get_device_private_key(record.id)
    assert private_key.startswith("-----BEGIN PRIVATE KEY-----")
    derived_public = (
        serialization.load_pem_private_key(
            private_key.encode("ascii"), password=None
        )
        .public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("ascii")
    )
    assert derived_public == device.public_key


def test_refresh_uses_native_device_info(tmp_path) -> None:
    db = Database(tmp_path / "native.db")
    db.migrate()
    store = AccountStore(db, SecretBox(b"n" * 32))
    _, storage = auth_payload()
    record, _ = store.add_imported(importer.import_from_storage(storage))
    from app.accounts.models import TokenBundle

    store.update_tokens(
        record.id,
        TokenBundle(
            token="old",
            refresh_token="refresh-1",
            token_expires_at=int(time.time()) + 60,
            refresh_expires_at=int(time.time()) + 86400,
        ),
    )
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"path": request.url.path, "body": json.loads(request.content)})
        return httpx.Response(
            200,
            json={
                "Result": {
                    "Token": "native-token",
                    "RefreshToken": "native-refresh",
                    "TokenExpireAt": "2099-01-01T00:00:00.000Z",
                    "RefreshExpireAt": "2099-06-01T00:00:00.000Z",
                    "ClientID": "ono9krqynydwx5",
                    "UserInfo": json.dumps({"UserID": "user-1"}),
                }
            },
        )

    refresher = TokenRefresher(
        store,
        transport=httpx.MockTransport(handler),
        use_device_info=True,
    )
    result = refresher.refresh(record.id)
    assert result.ok
    assert seen and seen[0]["path"] == "/trae/api/v3/oauth/ExchangeToken"
    body = seen[0]["body"]
    assert body["DeviceInfo"]["DeviceModel"]
    assert body["DeviceInfo"]["DeviceName"]
    assert body["DeviceProof"]["Signature"]
    assert body["DeviceProof"]["Nonce"]
    assert body["ClientSecret"] == ""
    assert store.get_secrets(record.id).token == "native-token"


def test_ensure_device_creates_distinct_registered_profiles(
    config, monkeypatch
) -> None:
    import re

    from app import main as main_module

    registered = iter(["665626515866379", "3480376282719385"])
    calls: list[str] = []

    def fake_register(device):
        calls.append(device.device_name)
        return next(registered)

    monkeypatch.setattr(main_module, "register_aha_device", fake_register)
    store = AccountStore(Database(config.db_path), SecretBox(b"d" * 32))
    store.db.migrate()
    _, storage = auth_payload()
    first = importer.import_from_storage(storage)
    record1, _ = store.add_imported(first)
    second = importer.import_from_storage(storage)
    second.profile.user_id = "user-2"
    record2, _ = store.add_imported(second)

    device1 = main_module._ensure_device(store, record1.id, config)
    device2 = main_module._ensure_device(store, record2.id, config)
    assert device1 is not None and device2 is not None
    assert device1.device_id == "665626515866379"
    assert device2.device_id == "3480376282719385"
    assert device1.device_id != device2.device_id
    assert len(calls) == 2
    for device in (device1, device2):
        assert re.fullmatch(r"[0-9]{10,16}", device.device_id)
        assert re.fullmatch(r"[0-9a-f]{64}", device.machine_id)
        assert re.fullmatch(r"[A-Z0-9]+-[A-Z0-9]{5}", device.device_name)
        assert device.device_manufacturer and device.cpu_brand
        assert device.public_key and device.private_key_pem
    # 再次调用保持不变，且密钥不变、不重复注册
    again = main_module._ensure_device(store, record1.id, config)
    assert again.device_id == device1.device_id
    assert again.machine_id == device1.machine_id
    assert again.public_key == device1.public_key
    assert store.get_device_private_key(record1.id) == device1.private_key_pem
    assert len(calls) == 2


def test_ensure_local_device_does_not_register_upstream(
    config, monkeypatch
) -> None:
    from app import main as main_module

    calls: list[str] = []

    def fake_register(device):
        calls.append(device.device_name)
        return "665626515866379"

    monkeypatch.setattr(main_module, "register_aha_device", fake_register)
    store = AccountStore(Database(config.db_path), SecretBox(b"d" * 32))
    store.db.migrate()
    _, storage = auth_payload()
    record, _ = store.add_imported(importer.import_from_storage(storage))

    device = main_module._ensure_local_device(store, record.id, config)
    assert device is not None
    assert main_module._device_marker(store, record.id) == "simulate"
    assert main_module._device_registered(store, record.id) == "0"
    assert calls == []
