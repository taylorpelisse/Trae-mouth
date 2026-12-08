"""把下游图片上传到上游，换取原生通道可引用的 image_id。

真实客户端不会把图片内联进请求：先向 /api/ide/v1/get_resource_upload_url
要一个预签名地址，PUT 到 TOS，再调 commit_resource_upload_result 确认，
消息里只留 ``{type: "image", image_id}``。原生 agent 任务只认这种引用，
内联 image_url 会被上游忽略（实测模型会回答没有看到图片）。

附件（PDF、文档、视频）走不通同样的路：``biz_type=remote_resource`` 能上传
成功，但 create_agent_task 不解析任何附件引用（实测九种写法全部被忽略），
所以附件在 ``ide_chat.attachment_text`` 里转成文本处理。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import ipaddress
import logging
import socket
import threading
import urllib.parse
import uuid
import zlib
from collections import OrderedDict
from typing import Any, Optional

import httpx

from .catalog import ide_headers

logger = logging.getLogger(__name__)

# 同一账号重复发送同一内容（多轮历史）不再重新上传
_CACHE_LIMIT = 256
_cache: "OrderedDict[tuple[str, str, str], str]" = OrderedDict()
_cache_lock = threading.Lock()

# 远程图片：单张上限 20MB，够覆盖截图和照片；不跟重定向，避免绕过内网检查
REMOTE_IMAGE_MAX_BYTES = 20 * 1024 * 1024
REMOTE_IMAGE_TIMEOUT = httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0)


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _cache_get(account_id: str, kind: str, digest: str) -> str:
    if not account_id:
        return ""
    with _cache_lock:
        value = _cache.get((account_id, kind, digest), "")
        if value:
            _cache.move_to_end((account_id, kind, digest))
        return value


def _cache_put(account_id: str, kind: str, digest: str, resource_id: str) -> None:
    if not account_id or not resource_id:
        return
    with _cache_lock:
        _cache[(account_id, kind, digest)] = resource_id
        _cache.move_to_end((account_id, kind, digest))
        while len(_cache) > _CACHE_LIMIT:
            _cache.popitem(last=False)


def _host_is_public(host: str) -> bool:
    """远程图片只允许公网地址，避免代用户访问内网（SSRF）。"""

    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        address = str(info[4][0]).split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return False
    return True


def _remote_media_type(raw: bytes, declared: str) -> str:
    """优先用响应头，缺失或不对时按文件头判断图片类型。"""

    if declared.startswith("image/"):
        return declared
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:2] == b"\xff\xd8":
        return "image/jpeg"
    if raw[:6] in {b"GIF87a", b"GIF89a"}:
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return ""


async def remote_image_data_url(
    url: str,
    *,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> str:
    """下载远程图片并转成 data URL；失败返回空串。

    只接受 http(s)、只解析公网地址、逐跳校验重定向、限制单张体积，避免
    网关变成访问内网的代理。最多跟 3 次跳转，常见图床 CDN 够用。
    """

    current = url
    async with httpx.AsyncClient(
        timeout=REMOTE_IMAGE_TIMEOUT,
        transport=transport,
        follow_redirects=False,
    ) as client:
        for _ in range(4):
            parsed = urllib.parse.urlsplit(current)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                return ""
            if not _host_is_public(parsed.hostname):
                logger.warning("remote image host rejected: %s", parsed.hostname)
                return ""
            try:
                async with client.stream(
                    "GET", current, headers={"Accept": "image/*"}
                ) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location") or ""
                        if not location:
                            return ""
                        current = urllib.parse.urljoin(current, location)
                        continue
                    if response.status_code != 200:
                        return ""
                    declared = (
                        response.headers.get("content-type") or ""
                    ).split(";", 1)[0].strip().lower()
                    length = response.headers.get("content-length")
                    if length:
                        try:
                            if int(length) > REMOTE_IMAGE_MAX_BYTES:
                                return ""
                        except ValueError:
                            pass
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw) > REMOTE_IMAGE_MAX_BYTES:
                            return ""
                    if not raw:
                        return ""
                    media = _remote_media_type(bytes(raw), declared)
                    if not media:
                        return ""
                    return (
                        "data:"
                        + media
                        + ";base64,"
                        + base64.b64encode(bytes(raw)).decode("ascii")
                    )
            except (httpx.HTTPError, OSError):
                return ""
    return ""


def parse_data_url(value: Any) -> Optional[tuple[str, bytes]]:
    """拆出 data URL 的 MIME 与字节；普通网址或非法内容返回 None。

    只接受内联 base64 内容。远程 URL 不支持：既避免网关代用户抓取任意
    地址，也因为上游原生通道只认上传后的引用编号。
    """

    if not isinstance(value, str) or not value.startswith("data:"):
        return None
    header, _, payload = value[5:].partition(",")
    if ";base64" not in header:
        return None
    mime = header.split(";", 1)[0].strip().lower()
    if not mime.startswith("image/"):
        return None
    try:
        raw = base64.b64decode(payload, validate=False)
    except (binascii.Error, ValueError):
        return None
    return (mime, raw) if raw else None


def _jpeg_size(raw: bytes) -> tuple[int, int]:
    index = 2
    total = len(raw)
    while index + 9 < total:
        if raw[index] != 0xFF:
            index += 1
            continue
        marker = raw[index + 1]
        if marker in {0x01, 0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        length = int.from_bytes(raw[index + 2:index + 4], "big")
        if length < 2:
            break
        if marker in {
            0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
            0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
        }:
            height = int.from_bytes(raw[index + 5:index + 7], "big")
            width = int.from_bytes(raw[index + 7:index + 9], "big")
            return width, height
        index += 2 + length
    return 0, 0


def _webp_size(raw: bytes) -> tuple[int, int]:
    chunk = raw[12:16]
    if chunk == b"VP8X" and len(raw) >= 30:
        width = int.from_bytes(raw[24:27], "little") + 1
        height = int.from_bytes(raw[27:30], "little") + 1
        return width, height
    if chunk == b"VP8 " and len(raw) >= 30:
        width = int.from_bytes(raw[26:28], "little") & 0x3FFF
        height = int.from_bytes(raw[28:30], "little") & 0x3FFF
        return width, height
    if chunk == b"VP8L" and len(raw) >= 25:
        bits = int.from_bytes(raw[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    return 0, 0


def image_size(raw: bytes) -> tuple[int, int]:
    """读 PNG / GIF / JPEG / WebP 的宽高；认不出时返回 0，交给调用方省略尺寸。"""

    width, height = 0, 0
    if raw[:8] == b"\x89PNG\r\n\x1a\n" and raw[12:16] == b"IHDR":
        width = int.from_bytes(raw[16:20], "big")
        height = int.from_bytes(raw[20:24], "big")
    elif raw[:6] in {b"GIF87a", b"GIF89a"}:
        width = int.from_bytes(raw[6:8], "little")
        height = int.from_bytes(raw[8:10], "little")
    elif raw[:2] == b"\xff\xd8":
        width, height = _jpeg_size(raw)
    elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        width, height = _webp_size(raw)
    if not (0 < width <= 8192 and 0 < height <= 8192):
        return 0, 0
    return width, height


def _crc32_hex(raw: bytes) -> str:
    return format(zlib.crc32(raw) & 0xFFFFFFFF, "08x")


async def _upload_resource(
    config: Any,
    token: str,
    user_id: str,
    device: Any,
    mime: str,
    raw: bytes,
    *,
    target: str,
    biz_type: str,
    kind: str,
    account_id: str = "",
    scale_param: Optional[dict[str, int]] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> str:
    """上传一份资源并返回上游引用编号；失败返回空串交给调用方回退。"""

    digest = hashlib.sha256(raw).hexdigest()
    cached = _cache_get(account_id, kind, digest)
    if cached:
        return cached

    base = str(getattr(config, "model_gateway", "") or "").rstrip("/")
    if not base:
        return ""
    headers = ide_headers(config, token, user_id, device, "chat_v3")
    headers["Content-Type"] = "application/json"

    owned = client is None
    if client is None:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=15.0, read=60.0, write=120.0, pool=15.0),
            transport=transport,
        )
    try:
        payload: dict[str, Any] = {"targets": [target], "biz_type": biz_type}
        if scale_param:
            payload["scale_param"] = scale_param
        response = await client.post(
            base + "/api/ide/v1/get_resource_upload_url",
            headers=headers,
            json=payload,
        )
        if response.status_code >= 400:
            logger.warning(
                "%s upload url rejected: HTTP %s %s",
                kind,
                response.status_code,
                response.text[:200],
            )
            return ""
        data = response.json()
        infos = data.get("store_infos") or []
        hosts = data.get("upload_hosts") or []
        info = infos[0] if infos and isinstance(infos[0], dict) else {}
        host = str(hosts[0]) if hosts else ""
        store_uri = str(info.get("store_uri") or "")
        if not host or not store_uri:
            logger.warning("%s upload url response missing store info", kind)
            return ""

        put = await client.put(
            f"https://{host}/{store_uri.lstrip('/')}",
            content=raw,
            headers={
                "Content-Type": mime or "application/octet-stream",
                "Authorization": str(info.get("auth") or ""),
                "Content-CRC32": _crc32_hex(raw),
            },
        )
        if put.status_code >= 400:
            logger.warning(
                "%s upload failed: HTTP %s %s", kind, put.status_code, put.text[:200]
            )
            return ""

        session_key = str(data.get("session_key") or "")
        if session_key:
            # 确认失败不影响引用本身，客户端同样忽略这一步的结果
            try:
                await client.post(
                    base + "/api/ide/v1/commit_resource_upload_result",
                    headers=headers,
                    json={
                        "oids": [store_uri],
                        "success_oids": [store_uri],
                        "session_key": session_key,
                        "biz_type": biz_type,
                    },
                )
            except httpx.HTTPError as exc:
                logger.warning("%s upload commit failed: %s", kind, exc)

        resource_id = str(info.get("override_resource_id") or store_uri)
        _cache_put(account_id, kind, digest, resource_id)
        logger.info("%s uploaded: %s (%d bytes)", kind, resource_id, len(raw))
        return resource_id
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        logger.warning("%s upload error: %s", kind, exc)
        return ""
    finally:
        if owned:
            await client.aclose()


async def upload_image(
    config: Any,
    token: str,
    user_id: str,
    device: Any,
    data_url: Any,
    *,
    account_id: str = "",
    transport: Optional[httpx.AsyncBaseTransport] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> str:
    """上传一张图片并返回上游引用编号；失败返回空串。

    接受内联 data URL 和 http(s) 直链：直链先下载再转 data URL，下载失败
    与上传失败一样返回空串，由调用方决定重试或回退。
    """

    value = data_url
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        value = await remote_image_data_url(value, transport=transport)
        if not value:
            return ""
    parsed = parse_data_url(value)
    if not parsed:
        return ""
    mime, raw = parsed
    width, height = image_size(raw)
    # 认不出格式时不要编造尺寸，让上游按原图处理
    suffix = f"_{width}x{height}" if width and height else ""
    return await _upload_resource(
        config,
        token,
        user_id,
        device,
        mime,
        raw,
        target=f"{uuid.uuid4().hex}{suffix}.trae",
        biz_type="image",
        kind="image",
        account_id=account_id,
        scale_param={"width": width, "height": height} if width and height else None,
        transport=transport,
        client=client,
    )


async def upload_video(
    config: Any,
    token: str,
    user_id: str,
    device: Any,
    raw: bytes,
    *,
    mime: str = "video/mp4",
    account_id: str = "",
    transport: Optional[httpx.AsyncBaseTransport] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> str:
    """上传一段参考视频并返回上游引用编号；失败返回空串。"""

    if not raw:
        return ""
    suffix = ".mov" if "quicktime" in mime else ".mp4"
    return await _upload_resource(
        config,
        token,
        user_id,
        device,
        mime or "video/mp4",
        raw,
        target=f"{uuid.uuid4().hex}{suffix}",
        biz_type="video",
        kind="video",
        account_id=account_id,
        transport=transport,
        client=client,
    )

