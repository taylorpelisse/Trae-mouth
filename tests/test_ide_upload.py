from __future__ import annotations

import asyncio
import base64
import json
import struct
import zlib
from types import SimpleNamespace

import httpx

from app.accounts.models import build_device
from app.upstream import ide_upload


def solid_png(size: int = 2, color=(255, 0, 0)) -> bytes:
    rows = b""
    for _ in range(size):
        rows += b"\x00" + bytes(color) * size

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows, 9))
        + chunk(b"IEND", b"")
    )


def make_config() -> SimpleNamespace:
    return SimpleNamespace(
        model_gateway="https://gw.example",
        ide_version="3.4.25",
        ide_version_code="20261118",
    )


def upload(transport, data_url, account_id="acc-1") -> str:
    return asyncio.run(
        ide_upload.upload_image(
            make_config(),
            "token-1",
            "user-1",
            build_device(),
            data_url,
            account_id=account_id,
            transport=transport,
        )
    )


def test_parse_data_url() -> None:
    raw = b"png-bytes"
    parsed = ide_upload.parse_data_url(
        "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    )
    assert parsed == ("image/png", raw)
    assert ide_upload.parse_data_url("https://example.com/a.png") is None
    assert ide_upload.parse_data_url("data:image/png,plain") is None
    assert ide_upload.parse_data_url("data:text/plain;base64,AAAA") is None


def test_image_size_detects_png() -> None:
    assert ide_upload.image_size(solid_png(3)) == (3, 3)
    assert ide_upload.image_size(b"not-an-image") == (0, 0)


def test_upload_image_flow_and_cache() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/api/ide/v1/get_resource_upload_url"):
            return httpx.Response(
                200,
                json={
                    "session_key": "session-1",
                    "upload_hosts": ["upload.example"],
                    "store_infos": [
                        {"store_uri": "tos/img/a_2x2.trae", "auth": "auth-1"}
                    ],
                },
            )
        if request.url.host == "upload.example":
            return httpx.Response(200, json={"success": 0})
        if request.url.path.endswith("/api/ide/v1/commit_resource_upload_result"):
            return httpx.Response(200, json={})
        return httpx.Response(404)

    ide_upload.clear_cache()
    transport = httpx.MockTransport(handler)
    data_url = "data:image/png;base64," + base64.b64encode(solid_png(2)).decode("ascii")

    assert upload(transport, data_url) == "tos/img/a_2x2.trae"
    assert calls == [
        "/api/ide/v1/get_resource_upload_url",
        "/tos/img/a_2x2.trae",
        "/api/ide/v1/commit_resource_upload_result",
    ]

    # 同账号同内容走缓存，不再发请求
    assert upload(transport, data_url) == "tos/img/a_2x2.trae"
    assert len(calls) == 3

    # 换账号不复用：store_uri 在各自用户目录下
    assert upload(transport, data_url, account_id="acc-2") == "tos/img/a_2x2.trae"
    assert len(calls) == 6


def test_upload_image_omits_scale_param_when_size_unknown() -> None:
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/ide/v1/get_resource_upload_url"):
            payloads.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "session_key": "session-1",
                    "upload_hosts": ["upload.example"],
                    "store_infos": [{"store_uri": "tos/img/a.trae", "auth": "auth-1"}],
                },
            )
        if request.url.host == "upload.example":
            return httpx.Response(200, json={"success": 0})
        return httpx.Response(200, json={})

    ide_upload.clear_cache()
    data_url = "data:image/bmp;base64," + base64.b64encode(b"BMfake").decode("ascii")
    assert upload(httpx.MockTransport(handler), data_url) == "tos/img/a.trae"
    assert payloads and "scale_param" not in payloads[0]
    assert payloads[0]["targets"][0].endswith(".trae")


def test_upload_image_failure_returns_empty() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    ide_upload.clear_cache()
    data_url = "data:image/png;base64," + base64.b64encode(solid_png(2)).decode("ascii")
    assert upload(httpx.MockTransport(handler), data_url) == ""


def test_upload_image_fetches_remote_url(monkeypatch) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.host == "img.example":
            return httpx.Response(
                200,
                headers={"content-type": "image/png"},
                content=solid_png(2),
            )
        if request.url.path.endswith("/api/ide/v1/get_resource_upload_url"):
            return httpx.Response(
                200,
                json={
                    "session_key": "session-1",
                    "upload_hosts": ["upload.example"],
                    "store_infos": [
                        {"store_uri": "tos/img/a_2x2.trae", "auth": "auth-1"}
                    ],
                },
            )
        if request.url.host == "upload.example":
            return httpx.Response(200, json={"success": 0})
        if request.url.path.endswith("/api/ide/v1/commit_resource_upload_result"):
            return httpx.Response(200, json={})
        return httpx.Response(404)

    # 远程下载要解析公网地址；测试里不依赖真实 DNS
    monkeypatch.setattr(ide_upload, "_host_is_public", lambda host: True)
    ide_upload.clear_cache()
    assert upload(httpx.MockTransport(handler), "https://img.example/a.png") == (
        "tos/img/a_2x2.trae"
    )
    assert "https://img.example/a.png" in calls


def test_upload_image_follows_remote_redirect(monkeypatch) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.host == "img.example":
            if request.url.path == "/a.png":
                return httpx.Response(302, headers={"location": "/b.png"})
            return httpx.Response(
                200,
                headers={"content-type": "application/octet-stream"},
                content=solid_png(2),
            )
        if request.url.path.endswith("/api/ide/v1/get_resource_upload_url"):
            return httpx.Response(
                200,
                json={
                    "upload_hosts": ["upload.example"],
                    "store_infos": [
                        {"store_uri": "tos/img/a_2x2.trae", "auth": "auth-1"}
                    ],
                },
            )
        if request.url.host == "upload.example":
            return httpx.Response(200, json={"success": 0})
        return httpx.Response(200, json={})

    monkeypatch.setattr(ide_upload, "_host_is_public", lambda host: True)
    ide_upload.clear_cache()
    assert upload(httpx.MockTransport(handler), "https://img.example/a.png") == (
        "tos/img/a_2x2.trae"
    )
    assert "https://img.example/a.png" in calls
    assert "https://img.example/b.png" in calls


def test_upload_image_rejects_private_remote_url(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("private urls must not be fetched")

    monkeypatch.setattr(ide_upload, "_host_is_public", lambda host: False)
    ide_upload.clear_cache()
    assert upload(httpx.MockTransport(handler), "http://127.0.0.1/a.png") == ""


def test_host_is_public_blocks_private_addresses() -> None:
    assert ide_upload._host_is_public("127.0.0.1") is False
    assert ide_upload._host_is_public("10.1.2.3") is False
    assert ide_upload._host_is_public("8.8.8.8") is True
