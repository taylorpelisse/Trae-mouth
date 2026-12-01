"""模型拥堵探针：每天对目录里的全部模型发一次极小的真实请求，按首字与排队位置定级。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from typing import Any, Iterable, Mapping, Optional

logger = logging.getLogger(__name__)

SETTING_KEY = "model_health_probe"
SETTING_MODELS_KEY = "model_health_models"

STATUS_SMOOTH = "smooth"
STATUS_NORMAL = "normal"
STATUS_BUSY = "busy"
STATUS_UNKNOWN = "unknown"

# 阈值：首字 3 秒内且无排队算顺畅；10 秒内或队列小于 500 算正常；其余拥堵
SMOOTH_FIRST_MS = 3000
BUSY_FIRST_MS = 10000
BUSY_QUEUE = 500
DEFAULT_PROMPT = "\u65e9"
DEFAULT_TIMEOUT = 30.0


def classify(first_token_ms: Optional[int], queue_position: Optional[int]) -> str:
    """把探测结果映射成状态；没有首字数据时算未知。"""

    if first_token_ms is None:
        return STATUS_UNKNOWN
    if queue_position is not None and queue_position >= BUSY_QUEUE:
        return STATUS_BUSY
    if first_token_ms > BUSY_FIRST_MS:
        return STATUS_BUSY
    if first_token_ms <= SMOOTH_FIRST_MS and not queue_position:
        return STATUS_SMOOTH
    return STATUS_NORMAL


def collect_models(
    catalog: Optional[Mapping[str, Any]], *, global_ide: bool = True
) -> list[dict[str, str]]:
    """从目录快照里取出要探测的模型；返回 id、config_name、通道。"""

    if not isinstance(catalog, Mapping):
        return []
    groups = catalog.get("groups")
    if not isinstance(groups, Mapping):
        return []
    collected: dict[str, dict[str, str]] = {}
    for channel, group in groups.items():
        if not isinstance(group, Mapping):
            continue
        if global_ide:
            if channel != "ide":
                continue
        elif channel not in {"remote", "work", "ide"}:
            continue
        for entry in group.get("models") or []:
            if not isinstance(entry, Mapping):
                continue
            config_name = str(entry.get("config_name") or "").strip()
            if not config_name:
                continue
            model_id = config_name if channel == "ide" else f"{channel}/{config_name}"
            collected.setdefault(
                model_id.lower(),
                {
                    "id": model_id,
                    "config_name": config_name,
                    "channel": str(channel),
                },
            )
    return list(collected.values())


class ModelHealthStore:
    """探测结果落库；状态查询与开关都走这里。"""

    def __init__(self, db: Any) -> None:
        self.db = db

    def enabled(self) -> bool:
        return self.db.get_setting(SETTING_KEY, "0") == "1"

    def set_enabled(self, enabled: bool) -> None:
        self.db.set_setting(SETTING_KEY, "1" if enabled else "0")

    def selected(self) -> list[str]:
        """探针选中的模型；空列表表示全部模型。"""

        raw = self.db.get_setting(SETTING_MODELS_KEY, "[]")
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return []
        if not isinstance(data, list):
            return []
        return [str(item) for item in data if str(item).strip()]

    def set_selected(self, models: Iterable[str]) -> None:
        cleaned = [str(item).strip() for item in models if str(item).strip()]
        self.db.set_setting(
            SETTING_MODELS_KEY, json.dumps(cleaned, ensure_ascii=False)
        )

    def save(
        self,
        model: str,
        name: str,
        status: str,
        first_token_ms: Optional[int],
        queue_position: Optional[int],
        error: str,
    ) -> None:
        now = int(time.time())
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO model_health "
                "(model, name, status, first_token_ms, queue_position, error, checked_at) "
                "VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(model) DO UPDATE SET name=excluded.name, "
                "status=excluded.status, first_token_ms=excluded.first_token_ms, "
                "queue_position=excluded.queue_position, error=excluded.error, "
                "checked_at=excluded.checked_at",
                (
                    model,
                    name,
                    status,
                    first_token_ms,
                    queue_position,
                    error[:300],
                    now,
                ),
            )

    def items(self) -> dict[str, dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT model, name, status, first_token_ms, queue_position, "
                "error, checked_at FROM model_health"
            ).fetchall()
        return {
            str(row["model"]).lower(): {
                "model": row["model"],
                "name": row["name"],
                "status": row["status"],
                "first_token_ms": row["first_token_ms"],
                "queue_position": row["queue_position"],
                "error": row["error"],
                "checked_at": row["checked_at"],
            }
            for row in rows
        }

    def checked_at(self) -> int:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT MAX(checked_at) AS at FROM model_health"
            ).fetchone()
        return int(row["at"] or 0) if row else 0


async def _probe_one(
    config: Any,
    native_agent: Any,
    secret: Any,
    record: Any,
    device: Any,
    item: Mapping[str, str],
    *,
    prompt: str,
    timeout: float,
) -> tuple[Optional[int], Optional[int], str]:
    """探测单个模型，返回 (首字毫秒, 排队位置, 错误)。"""

    conversation_id = uuid.uuid4().hex[:24]
    body = native_agent.build_create_body(
        {
            "config_name": item["config_name"],
            "config_source": int(getattr(config, "config_source", 1) or 1),
        },
        config,
        device,
        conversation_id=conversation_id,
        prompt=prompt,
        entries=[],
        effort="",
    )
    body["user_id"] = record.user_id
    body["device_id"] = device.device_id
    body["extra"]["auth_token"] = secret.token
    start = time.time()
    first_token_ms: Optional[int] = None
    queue_position: Optional[int] = None
    error = ""
    stream = native_agent.stream_native(
        config,
        secret.token,
        record.user_id,
        device,
        body,
        native_agent.CREATE_PATH,
    )
    try:
        async with asyncio.timeout(timeout):
            async with contextlib.aclosing(stream) as events:
                async for event in events:
                    name = str(event.get("event") or "")
                    data = event.get("data") if isinstance(event.get("data"), Mapping) else {}
                    if name == "request_wait_in_queue":
                        position = data.get("position")
                        if isinstance(position, int):
                            queue_position = max(queue_position or 0, position)
                    if name == "error":
                        error = str(data.get("message") or data.get("error") or "error")[:200]
                        break
                    if name in {"thought", "text_delta", "reasoning_delta", "output"}:
                        first_token_ms = int((time.time() - start) * 1000)
                        break
    except TimeoutError:
        error = "timeout"
    except Exception as exc:  # noqa: BLE001
        error = str(exc)[:200]
    return first_token_ms, queue_position, error


async def probe_all(
    config: Any,
    accounts: Any,
    store: ModelHealthStore,
    catalog: Optional[Mapping[str, Any]],
    *,
    global_ide: bool = True,
    prompt: str = DEFAULT_PROMPT,
    timeout: float = DEFAULT_TIMEOUT,
    gap: Optional[float] = None,
    only: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """按目录全量探测一次；每个模型探测完立刻落库。

    ``only`` 非空时只探测这些模型（设置页勾选），空表示全部。
    """

    from .upstream import native_agent
    from .main import _ensure_device  # 延迟导入，避免应用工厂循环依赖

    models = collect_models(catalog, global_ide=global_ide)
    if only:
        wanted = {str(item).lower() for item in only}
        models = [item for item in models if item["id"].lower() in wanted]
    started = int(time.time())
    items: list[dict[str, Any]] = []
    if not models:
        return {"at": started, "finished": started, "total": 0, "items": items}

    records: list[tuple[Any, Any]] = []
    for candidate in accounts.list():
        if getattr(candidate, "status", "") != "active":
            continue
        sec = accounts.get_secrets(candidate.id)
        if sec is None or not sec.token:
            continue
        records.append((candidate, sec))
    if not records:
        return {"at": started, "finished": started, "total": 0, "items": items}

    devices: dict[str, Any] = {}
    interval = float(gap if gap is not None else getattr(config, "native_interval", 0) or 0)
    for index, item in enumerate(models):
        if index:
            await asyncio.sleep(max(0.0, interval))
        # 轮询账号：每个模型换一个账号，避免同一个账号连续被探测
        record, secret = records[index % len(records)]
        device = devices.get(record.id)
        if device is None:
            device = _ensure_device(accounts, record.id, config)
            devices[record.id] = device
        first_token_ms, queue_position, error = await _probe_one(
            config,
            native_agent,
            secret,
            record,
            device,
            item,
            prompt=prompt,
            timeout=timeout,
        )
        status = classify(first_token_ms, queue_position)
        store.save(
            item["id"],
            item["config_name"],
            status,
            first_token_ms,
            queue_position,
            error,
        )
        items.append(
            {
                "model": item["id"],
                "status": status,
                "first_token_ms": first_token_ms,
                "queue_position": queue_position,
                "error": error,
            }
        )
        logger.info(
            "model health %s -> %s (account=%s first=%sms queue=%s%s)",
            item["id"],
            status,
            getattr(record, "username", "") or record.id,
            first_token_ms,
            queue_position,
            (" err=" + error) if error else "",
        )
    return {
        "at": started,
        "finished": int(time.time()),
        "total": len(items),
        "items": items,
    }
