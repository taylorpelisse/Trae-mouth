from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import time
import uuid
import zlib
from typing import Any, Optional

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from ..accounts.models import DeviceProfile

REGISTER_URL = "https://log.snssdk.com/service/2/desktop/device_register/"
AID = 787976
APP_NAME = "Trae CN"
PACKAGE = "com.trae.app"
CHANNEL = "stable"

# AHA 客户端 tc 信封格式：AES-128-CBC(PKCS7) + SHA512 前缀校验，
# 密钥/IV 由随机 32 字节与固定盐派生，header 明文携带随机 32 字节。
TC_MAGIC = b"tc\x05\x10\x00\x00"
_TC_KDF_SALT = bytes.fromhex(
    "4dd4c2e6b83162090e52b3c7a6733ba4"
    "1cb2462b829ab58a196b39db57177524"
    "f49baf7f08e8d68d26a72e37c1a95a2f"
    "1f05a51892aef2949732b62a38aadd58"
)


def _kdf(random32: bytes) -> tuple[bytes, bytes]:
    first = hashlib.sha512(random32).digest()
    second = hashlib.sha512(first + _TC_KDF_SALT).digest()
    return second[:16], second[16:32]


def _pkcs7_pad(data: bytes) -> bytes:
    pad = 16 - len(data) % 16
    return data + bytes([pad]) * pad


def _pkcs7_unpad(data: bytes) -> bytes:
    if not data:
        raise ValueError("empty plaintext")
    pad = data[-1]
    if pad < 1 or pad > 16 or data[-pad:] != bytes([pad]) * pad:
        raise ValueError("invalid pkcs7 padding")
    return data[:-pad]


def encrypt_tc(raw: bytes, random32: Optional[bytes] = None) -> bytes:
    compressor = zlib.compressobj(
        level=zlib.Z_DEFAULT_COMPRESSION, method=zlib.DEFLATED, wbits=31
    )
    compressed = compressor.compress(raw) + compressor.flush()
    payload = hashlib.sha512(compressed).digest() + compressed
    random32 = random32 or os.urandom(32)
    key, iv = _kdf(random32)
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ciphertext = encryptor.update(_pkcs7_pad(payload)) + encryptor.finalize()
    return TC_MAGIC + random32 + ciphertext


def decrypt_tc(body: bytes) -> bytes:
    if body[: len(TC_MAGIC)] != TC_MAGIC:
        raise ValueError("unexpected tc envelope")
    random32 = body[len(TC_MAGIC) : len(TC_MAGIC) + 32]
    ciphertext = body[len(TC_MAGIC) + 32 :]
    key, iv = _kdf(random32)
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    payload = _pkcs7_unpad(decryptor.update(ciphertext) + decryptor.finalize())
    if len(payload) < 64:
        raise ValueError("truncated tc payload")
    digest, compressed = payload[:64], payload[64:]
    if hashlib.sha512(compressed).digest() != digest:
        raise ValueError("tc digest mismatch")
    return gzip.decompress(compressed)


def _identity(device: DeviceProfile) -> tuple[str, str, str]:
    """从模拟设备档案派生一套稳定、格式真实的硬件标识。"""

    seed = "|".join(
        [
            str(device.machine_id or ""),
            str(device.device_name or ""),
            str(device.device_model or device.brand or ""),
        ]
    ).encode("utf-8")
    digest = hashlib.sha256(seed).digest()
    raw_uuid = bytearray(digest[:16])
    raw_uuid[6] = (raw_uuid[6] & 0x0F) | 0x40
    raw_uuid[8] = (raw_uuid[8] & 0x3F) | 0x80
    pc_uuid = str(uuid.UUID(bytes=bytes(raw_uuid))).upper()

    hex32 = hashlib.sha256(b"serial|" + seed).hexdigest()[:32].upper()
    pc_serial = "_".join(hex32[i : i + 4] for i in range(0, 32, 4)) + "."
    mac_bytes = bytearray(hashlib.sha256(b"mac|" + seed).digest()[:6])
    mac_bytes[0] = (mac_bytes[0] & 0xFE) | 0x02
    mc = ":".join(f"{value:02X}" for value in mac_bytes)
    return pc_uuid, pc_serial, mc


def build_register_payload(
    device: DeviceProfile,
    *,
    now: Optional[float] = None,
) -> tuple[dict[str, str], dict[str, str], bytes]:
    app_version = str(device.app_version or "3.4.38")
    os_version = str(device.os_release or "10.0.26300")
    device_model = str(device.device_model or device.brand or "83DG")
    language = str(device.language or "zh-CN")
    pc_uuid, pc_serial, mc = _identity(device)

    header = {
        "device_id": 0,
        "install_id": 0,
        "aid": AID,
        "os": "Windows",
        "device_platform": "PC",
        "mc": mc,
        "channel": CHANNEL,
        "package": PACKAGE,
        "language": language,
        "app_version": app_version,
        "os_version": os_version,
        "device_model": device_model,
        "time_zone": 8,
        "tz_name": "Asia/Shanghai",
        "tz_offset": 28800,
        "app_region": "cn",
        "app_language": language,
        "display_name": APP_NAME,
        "pc_uuid": pc_uuid,
        "pc_serial": pc_serial,
    }
    body = {
        "header": header,
        "_gen_time": time.time() if now is None else now,
        "magic_tag": "ss_app_log",
    }
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    encrypted = encrypt_tc(raw)

    params = {
        "aid": str(AID),
        "channel": CHANNEL,
        "os": "Windows",
        "os_version": os_version,
        "device_platform": "PC",
        "version_code": app_version,
        "pc_uuid": pc_uuid,
        "pc_serial": pc_serial,
        "tt_data": "a",
    }
    headers = {
        "Content-Type": "application/octet-stream;tt-data=a",
        "User-Agent": "",
        "Accept-Encoding": "gzip, deflate",
    }
    return params, headers, encrypted


def register_device(
    device: DeviceProfile,
    *,
    timeout: float = 10.0,
    transport: Optional[httpx.BaseTransport] = None,
) -> str:
    """为模拟设备向上游 AHA 注册接口换回合法 device_id。"""

    params, headers, encrypted = build_register_payload(device)
    client_kwargs: dict[str, Any] = {"timeout": timeout}
    if transport is not None:
        client_kwargs["transport"] = transport
    with httpx.Client(**client_kwargs) as client:
        response = client.post(
            REGISTER_URL,
            params=params,
            content=encrypted,
            headers=headers,
        )
        response.raise_for_status()
        data = response.json()
    device_id = str(data.get("device_id_str") or data.get("device_id") or "").strip()
    if not re.fullmatch(r"\d{10,16}", device_id) or int(device_id) <= 0:
        raise RuntimeError(f"upstream device register rejected: {data}")
    return device_id
