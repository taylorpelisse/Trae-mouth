from __future__ import annotations

import json
import re

import httpx
import pytest

from app.accounts.models import build_device
from app.upstream.aha_register import (
    REGISTER_URL,
    decrypt_tc,
    encrypt_tc,
    register_device,
)


def test_tc_envelope_roundtrip() -> None:
    raw = json.dumps({"magic_tag": "ss_app_log", "header": {"aid": 787976}}).encode()
    body = encrypt_tc(raw, random32=b"\x01" * 32)
    assert body.startswith(b"tc\x05\x10\x00\x00")
    assert decrypt_tc(body) == raw


def test_register_device_builds_encrypted_request_and_parses_response() -> None:
    device = build_device(app_version="2.3.113839", ide_version="3.4.30")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "server_time": 1797521585,
                "device_id": 665626515866379,
                "install_id": 665626515870475,
                "new_user": 1,
                "device_id_str": "665626515866379",
                "install_id_str": "665626515870475",
            },
        )

    device_id = register_device(
        device, transport=httpx.MockTransport(handler), timeout=5.0
    )
    assert device_id == "665626515866379"
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "POST"
    assert str(request.url).startswith(REGISTER_URL)
    params = dict(request.url.params)
    assert params["aid"] == "787976"
    assert params["channel"] == "stable"
    assert params["os"] == "Windows"
    assert params["device_platform"] == "PC"
    assert params["version_code"] == "2.3.113839"
    assert params["tt_data"] == "a"
    assert request.headers["content-type"] == "application/octet-stream;tt-data=a"

    payload = json.loads(decrypt_tc(request.content))
    header = payload["header"]
    assert payload["magic_tag"] == "ss_app_log"
    assert header["aid"] == 787976
    assert header["device_id"] == 0
    assert header["install_id"] == 0
    assert header["os"] == "Windows"
    assert header["device_platform"] == "PC"
    assert header["package"] == "com.trae.app"
    assert header["app_version"] == "2.3.113839"
    assert header["os_version"] == device.os_release
    assert header["device_model"] == device.device_model
    assert header["pc_uuid"] == params["pc_uuid"]
    assert header["pc_serial"] == params["pc_serial"]
    assert re.fullmatch(r"[0-9A-F]{8}-[0-9A-F]{4}-4[0-9A-F]{3}-[089AB][0-9A-F]{3}-[0-9A-F]{12}", header["pc_uuid"])
    assert re.fullmatch(r"(?:[0-9A-F]{4}_){7}[0-9A-F]{4}\.", header["pc_serial"])
    assert re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", header["mc"])
    assert int(header["mc"].split(":")[0], 16) & 0x03 == 0x02


def test_register_device_rejects_failed_registration() -> None:
    device = build_device()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "server_time": 1797521585,
                "device_id": 0,
                "install_id": 0,
                "device_id_str": "0",
                "install_id_str": "0",
            },
        )

    with pytest.raises(RuntimeError):
        register_device(device, transport=httpx.MockTransport(handler), timeout=5.0)
