from __future__ import annotations

import uuid
from typing import Any, Optional

import httpx

from ..accounts.models import DeviceProfile
from ..config import Config


# 上游把 VersionCode 当模型配置的分区键（config opt 里有 AppId/Function/
# ConfigName/VersionCode/IdeVersion/AgentType），chat_v3 与 solo_agent 各一套；
# 拿别的通道的值去查就是 4001 config item is empty。所以按通道分别取值。
_CHANNEL_VERSION_SETTINGS = {
    "ide": "ide_version_code",
    "chat_v3": "ide_version_code",
    "solo": "solo_version_code",
    "solo_agent": "solo_version_code",
    "remote": "remote_version_code",
    "solo_agent_remote": "remote_version_code",
    "work": "work_version_code",
    "solo_work_remote": "work_version_code",
}
# web 通道官方不发版本码；值为 0 或空时这个头整个不出现在请求里。
_WEB_CHANNELS = {
    "solo_agent_remote",
    "solo_work_remote",
}


def channel_version_code(
    config: Config, function: str = "", channel: str = ""
) -> str:
    """这个通道该发的 VersionCode；空串表示不发该头。"""

    key = (channel or function or "chat_v3").strip()
    field = _CHANNEL_VERSION_SETTINGS.get(key)
    if field is None:
        if key in _WEB_CHANNELS:
            return ""
        field = "ide_version_code"
    value = str(getattr(config, field, "") or "").strip()
    return "" if value in {"", "0"} else value


def ide_headers(
    config: Config,
    token: str,
    user_id: str,
    device: DeviceProfile,
    function: str = "chat_v3",
    request_id: str = "",
    channel: str = "",
) -> dict[str, str]:
    trace = uuid.uuid4().hex
    # 版本与版本码跟随全局设置，不读账号设备档案：改一处配置即全部账号生效，
    # 也不用刷库（版本码本就不参与账号绑定）。
    headers = {
        "Authorization": f"Cloud-IDE-JWT {token}",
        "X-Cloudide-Token": token,
        "X-Ide-Token": token,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-App-Id": "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8",
        "X-App-Version": "default",
        "X-Ide-Version": str(getattr(config, "ide_version", "") or ""),
        "X-Ide-Version-Type": "stable",
        "X-Plugin-Channel": "desktop",
        # 文本通道硬要求这个头：删掉就是 4001 param is invalid（实测）
        "X-Ide-Function": function,
        "X-Request-Id": request_id or str(uuid.uuid4()),
        "X-Custom-Trace-Id": trace,
        "X-Flow-Traceparent": f"04-{trace}-{uuid.uuid4().hex[:16]}-01",
        "request-traffic-type": "prod",
        "X-Device-Cpu": device.cpu_manufacturer or device.cpu or "AMD",
        "X-Device-Id": device.device_id,
        "X-Machine-Id": device.machine_id,
        "X-Device-Brand": device.device_model or device.brand,
        "X-Device-Type": device.os_name or device.device_type or "windows",
        "X-Os-Version": device.os_version or "Windows 11 Pro",
        "User-Agent": "",
    }
    version_code = channel_version_code(config, function, channel)
    if version_code:
        headers["X-App-Version-Code"] = version_code
        headers["X-Ide-Version-Code"] = version_code
    return headers


def web_headers(
    config: Config, token: str, user_id: str, channel: str = ""
) -> dict[str, str]:
    headers = {
        "Authorization": f"Cloud-IDE-JWT {token}",
        "Content-Type": "application/json",
        "X-Trae-Client-Type": "web",
        "X-Preferenced-Language": "zh-CN",
        "x-user-region": "CN",
        "Origin": config.trae_web_origin,
        "Referer": config.trae_web_origin + "/",
        "x-uid": user_id,
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"
        ),
    }
    if channel:
        version_code = channel_version_code(config, channel=channel)
        if version_code:
            headers["X-IDE-Version-Code"] = version_code
    return headers


def _walk_models(node: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            models = value.get("models")
            if isinstance(models, list):
                function = value.get("function") or value.get("raw_chat_function") or ""
                for model in models:
                    if isinstance(model, dict):
                        item = dict(model)
                        item.setdefault("_function", function)
                        found.append(item)
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(node)
    return found


def fetch_web_models(
    config: Config,
    token: str,
    user_id: str,
    transport: Optional[httpx.BaseTransport] = None,
) -> dict[str, Any]:
    url = (
        f"{config.web_api_base}/models"
        "?functions=solo_agent_remote%2Csolo_work_remote"
        "&show_custom_model=true"
    )
    with httpx.Client(timeout=30, transport=transport) as client:
        response = client.get(url, headers=web_headers(config, token, user_id))
    if response.status_code >= 400:
        return {
            "ok": False,
            "status": response.status_code,
            "error": response.text[:300],
            "models": [],
        }
    try:
        body = response.json()
    except ValueError:
        return {"ok": False, "status": response.status_code, "error": "invalid JSON", "models": []}
    models = _walk_models(body)
    names = sorted(
        {
            str(m.get("config_name") or m.get("name") or m.get("model_name") or "")
            for m in models
            if (m.get("config_name") or m.get("name") or m.get("model_name"))
        }
    )
    return {"ok": True, "status": response.status_code, "models": names}


def fetch_ide_configs(
    config: Config,
    token: str,
    user_id: str,
    device: DeviceProfile,
    function: str = "chat_v3",
    transport: Optional[httpx.BaseTransport] = None,
) -> dict[str, Any]:
    url = f"{config.model_gateway}/api/ide/v1/get_detail_param"
    body = {
        "function": function,
        "config_names": None,
        "need_prompt": False,
        "current_config_info": None,
        "poly_prompt": True,
        "mode_type": None,
        "agent_type": None,
    }
    with httpx.Client(timeout=30, transport=transport) as client:
        response = client.post(
            url,
            headers=ide_headers(config, token, user_id, device, function),
            json=body,
        )
    if response.status_code >= 400:
        return {
            "ok": False,
            "status": response.status_code,
            "error": response.text[:300],
            "configs": [],
        }
    try:
        data = response.json()
    except ValueError:
        return {"ok": False, "status": response.status_code, "error": "invalid JSON", "configs": []}
    rows = data.get("config_info_list") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        nested = data.get("data") if isinstance(data, dict) else None
        rows = nested.get("config_info_list") if isinstance(nested, dict) else []
    configs: list[dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        details = row.get("model_detail_list")
        details = details if isinstance(details, list) else []
        provider_ids = [
            str(d.get("model_name"))
            for d in details
            if isinstance(d, dict) and d.get("model_name")
        ]
        configs.append(
            {
                "config_name": row.get("config_name") or row.get("name") or "",
                "usage": row.get("usage") or "",
                "model_names": provider_ids,
            }
        )
    return {"ok": True, "status": response.status_code, "configs": configs}


def test_account(
    config: Config,
    token: str,
    user_id: str,
    device: DeviceProfile,
    transport: Optional[httpx.BaseTransport] = None,
) -> dict[str, Any]:
    web = fetch_web_models(config, token, user_id, transport=transport)
    ide = fetch_ide_configs(config, token, user_id, device, transport=transport)
    return {
        "ok": bool(web.get("ok") or ide.get("ok")),
        "web": web,
        "ide": ide,
    }
