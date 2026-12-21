from __future__ import annotations

import asyncio
import builtins
import datetime as dt
import json
import os
import time
import uuid
from typing import Any, AsyncIterator, Mapping, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from .accounts.router import AccountRouter
from .accounts.store import AccountStore, STATUS_ACTIVE
from .admin import AdminStore
from .api_keys import ApiKeyStore
from . import checkin as checkin_service
from . import update as update_service
from . import maintenance as maintenance_service
from .config import Config
from .db import Database
from . import features
from . import fingerprint
from . import media_gen
from .security import now_ts
from .upstream import ide_chat, native_agent, native_v5
from .upstream.ide_chat import UpstreamError, map_usage

SESSION_COOKIE = "tm_session"


class SettingsPatchBody(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)


class ModelAliasesBody(BaseModel):
    items: list[dict[str, Any]] = Field(default_factory=list)


class FingerprintRulesBody(BaseModel):
    items: list[dict[str, Any]] = Field(default_factory=list)


class ImageGenerationBody(BaseModel):
    prompt: str = ""
    size: str = "1024x1024"
    watermark: bool = False
    reference_ids: list[str] = Field(default_factory=list)


class VideoGenerationBody(BaseModel):
    prompt: str = ""
    resolution: str = "720p"
    ratio: str = "adaptive"
    duration: int = 5
    watermark: bool = False
    reference_image_ids: list[str] = Field(default_factory=list)
    reference_video_id: str = ""


class PlaygroundBody(BaseModel):
    model: str = ""
    message: str = ""
    # 必填：测试直接用这个账号的令牌发上游，没有默认账号可选
    account_id: str = ""
    one_m: bool = True
    reasoning_effort: str = ""
    stream: bool = True
    # 工具探针：在原生工具通道上附带一个无参测试工具，验证整条工具链是否可用
    probe: bool = False


class CheckinBody(BaseModel):
    account_id: str = ""


def _parse_range(value: str, default: int = 14) -> int:
    raw = str(value or "").strip().lower()
    if raw.endswith("d"):
        raw = raw[:-1]
    try:
        days = int(raw)
    except ValueError:
        return default
    return max(1, min(90, days))


def _day_labels(days: int) -> list[str]:
    today = dt.date.today()
    return [
        (today - dt.timedelta(days=offset)).isoformat()
        for offset in range(days - 1, -1, -1)
    ]


def _calendar_range(value: str) -> tuple[dt.date, dt.date]:
    """自然周期：本周周一到周日、本月 1 号到月末；其他按最近 N 天。

    仪表盘的使用趋势与积分收支共用这一套口径，横轴要铺满整个周期，
    没有数据的日期显示为 0，不能以今天为最后一天截断。
    """

    today = dt.date.today()
    raw = str(value or "week").strip().lower()
    if raw in {"today", "1d"}:
        return today, today
    if raw in {"month", "30d"}:
        start = today.replace(day=1)
        end = (start + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
        return start, end
    if raw in {"week", "7d"}:
        start = today - dt.timedelta(days=today.weekday())
        return start, start + dt.timedelta(days=6)
    days = _parse_range(raw, 7)
    return today - dt.timedelta(days=days - 1), today


def create_admin_console_router(
    *,
    config: Config,
    db: Database,
    accounts: AccountStore,
    api_keys: ApiKeyStore,
    admin: AdminStore,
    refresher: Any,
    catalog_cache: Any,
    account_router: AccountRouter,
    model_catalog_for: Any,
    version: str,
    started_at: int,
    checkin: Any,
    maintenance: Any,
    media: Any,
    pools: Any,
    transport: Any = None,
    ensure_device: Any = None,
    coordinator: Any = None,
    boot_id: str = "",
) -> APIRouter:
    router = APIRouter(prefix="/admin/api")

    def current_admin(request: Request) -> str:
        token = request.cookies.get(SESSION_COOKIE, "")
        user_id = admin.get_session(token)
        if user_id:
            return user_id
        if getattr(request.state, "admin_token_id", None) is not None:
            return f"token:{getattr(request.state, 'admin_token_name', '')}"
        raise HTTPException(status_code=401, detail="login required")

    def settings_payload() -> dict[str, Any]:
        raw = {
            "upstream_mode": "ide",
            "upstream_base_url": config.model_gateway,
            "web_api_base": config.web_api_base,
            "upstream_timeout": 600,
            "upstream_connect_timeout": 30,
            "ide_version": config.ide_version,
            "ide_version_code": config.ide_version_code,
            "solo_version_code": config.solo_version_code,
            "remote_version_code": config.remote_version_code,
            "work_version_code": config.work_version_code,
            "catalog_function": "chat_v3",
            "allow_unknown_models": False,
            "native_tools": config.native_tools,
            "native_v5": config.native_v5,
            "auto_update": config.auto_update,
            "auto_update_scope": config.auto_update_scope,
            "send_max_tokens": False,
            "send_reasoning_effort": True,
            "sse_heartbeat": 0,
            "model_cache_ttl": config.model_catalog_ttl,
            "default_concurrency": config.default_concurrency,
            "account_max_concurrency": config.default_concurrency,
            "account_cooldown_seconds": config.account_cooldown,
            "account_failover_limit": config.account_failover_limit,
            "min_account_credits": config.min_account_credits,
            "prefer_expiring_credits": config.prefer_expiring_credits,
            # 续期开关、单会话消耗占比（百分比）与原生通道最小间隔
            "refresh_device_info": config.refresh_device_info,
            "session_credit_share": round(
                config.account_rotation_credit_share * 100, 1
            ),
            "native_interval": config.native_interval,
            # 原生通道瞬时故障（连接失败、5xx、4011）的重试次数，0 表示不重试
            "native_retries": config.native_retries,
            "first_token_timeout": config.first_token_timeout,
            "billing_window_seconds": config.billing_window_seconds,
            "billing_scan_seconds": config.billing_scan_seconds,
            "session_sticky_ttl": config.conversation_affinity_ttl,
            "token_refresh_enabled": config.token_refresh_enabled,
            "token_refresh_margin": config.refresh_window,
            "telemetry_retention_days": 30,
            "refresh_interval": config.refresh_interval,
            "reasoning_as_content": config.reasoning_as_content,
            "strict_tool_args": config.strict_tool_args,
            "native_early_tool_header": config.native_early_tool_header,
            "global_ide": config.global_ide,
            "models_list_ide": config.models_list_ide,
            "models_list_solo": config.models_list_solo,
            "models_list_remote": config.models_list_remote,
            "models_list_work": config.models_list_work,
            "prewarm_catalogs": config.prewarm_catalogs,
            "fingerprint_clean": config.fingerprint_clean,
            "max_request_bytes": config.max_request_bytes,
            "tool_result_max_chars": config.tool_result_max_chars,
            "history_max_chars": config.history_max_chars,
            "history_max_messages": config.history_max_messages,
            "native_history_ratio": config.native_history_ratio,
            "text_history_ratio": config.text_history_ratio,
            "model_gateway": config.model_gateway,
            "auth_host": config.trae_auth_host,
            "client_id": config.trae_client_id,
            "allow_local_import": config.allow_local_import,
            "checkin_auto": config.checkin_auto,
            "checkin_auto_time": config.checkin_auto_time,
            "checkin_ungrouped": config.checkin_ungrouped,
            "account_stagger_seconds": config.account_stagger_seconds,
            "account_jitter_seconds": config.account_jitter_seconds,
            "token_refresh_margin_hours": config.token_refresh_margin_hours,
            "keepalive_time": config.keepalive_time,
            "credit_refresh_times": config.credit_refresh_times,
            "catalog_refresh_time": config.catalog_refresh_time,
            "version": version,
        }
        return raw

    def pool_scope(pool_id: str) -> Optional[set[str]]:
        """手动刷新的账号范围：None 表示全部启用账号。

        ``pool_id`` 是账号页左上角选中的池：``none`` 表示未分组的账号，其余是
        池 id（不存在时 404，避免悄悄刷成全部账号）。
        """
        pool_id = str(pool_id or "").strip()
        if not pool_id:
            return None
        if pool_id == "none":
            return {
                record.id for record in accounts.list() if not record.pool_id
            }
        if pools.get(pool_id) is None:
            raise HTTPException(status_code=404, detail="账号池不存在")
        return accounts.pool_account_ids(pool_id)

    def all_credits(
        refresh: bool = False, pool_id: str = "", account_id: str = ""
    ) -> dict[str, Any]:
        """积分列表只读本地记录，不请求上游；带 refresh 时在后台错峰刷新一次。"""
        started = False
        if refresh:
            scope = pool_scope(pool_id)
            account_id = str(account_id or "").strip()
            if account_id:
                if accounts.get(account_id) is None:
                    raise HTTPException(status_code=404, detail="account not found")
                scope = {account_id}
            started = maintenance.start_manual("credits", only=scope)
        records = [row for row in accounts.list() if row.status == STATUS_ACTIVE]
        items = []
        for record in records:
            cached = maintenance_service.cached_credit(db, record.id)
            items.append(
                {
                    "account_id": record.id,
                    "account_label": record.label or record.username or record.id,
                    "plan": record.plan or "",
                    "balance": cached["balance"],
                    "used_today": cached["used_today"],
                    "updated_at": cached["updated_at"],
                    # 14 天内会过期的权益包，按到期时间升序
                    "expiring": cached.get("expiring", []),
                    "ok": True,
                    "message": "",
                }
            )
        available = sum(
            item["balance"] for item in items if isinstance(item["balance"], (int, float))
        )
        used_today = sum(
            item["used_today"]
            for item in items
            if isinstance(item["used_today"], (int, float))
        )
        return {
            "supported": True,
            "credits": round(available, 2) if available or items else None,
            "available": round(available, 2) if available or items else None,
            "used_today": round(used_today, 2),
            "today_used": round(used_today, 2),
            "updated_at": max((item["updated_at"] for item in items), default=0)
            or now_ts(),
            "refreshing": started or maintenance.is_running("credits"),
            "started": started,
            "accounts": [
                {
                    "account_id": item["account_id"],
                    "account_label": item["account_label"],
                    "plan": item["plan"],
                    "balance": item["balance"],
                    "used_today": item["used_today"],
                    "expiring": item["expiring"],
                    "ok": item["ok"],
                    "message": item["message"],
                }
                for item in items
            ],
        }

    @router.get("/status")
    def status() -> dict[str, Any]:
        # 公开接口只回答是否已初始化，不暴露版本号
        return {"initialized": admin.has_admin()}

    @router.get("/metrics")
    def metrics(range: str = "14d", _: str = Depends(current_admin)) -> dict[str, Any]:
        days = _parse_range(range, 14)
        labels = _day_labels(days)
        series: dict[str, dict[str, Any]] = {
            label: {
                "day": label,
                "requests": 0,
                "errors": 0,
                "total_tokens": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cached_tokens": 0,
                "credits": 0.0,
                "billed_cached": 0,
                "billed_prompt": 0,
                "billed_count": 0,
                "first_token_total": 0,
                "first_token_count": 0,
            }
            for label in labels
        }
        # 读每日汇总而不是调用日志：日志只留最近 10000 条，按日志统计会让
        # 今日和近 7/14/30 天的数字随裁剪变少
        with db.read() as conn:
            rows = conn.execute(
                "SELECT day, requests, errors, total_tokens, prompt_tokens, "
                "completion_tokens, cached_tokens, credits, billed_cached, "
                "billed_prompt, billed_count, "
                "first_token_total AS ft_total, first_token_count AS ft_count "
                "FROM usage_daily WHERE day >= ? ORDER BY day",
                (labels[0],),
            ).fetchall()
            today_row = conn.execute(
                "SELECT requests, errors, total_tokens, cached_tokens, credits, "
                "billed_cached, billed_prompt, billed_count "
                "FROM usage_daily WHERE day = ?",
                (dt.date.today().isoformat(),),
            ).fetchone()
        for row in rows:
            item = series.get(str(row["day"]))
            if not item:
                continue
            item["requests"] = int(row["requests"] or 0)
            item["errors"] = int(row["errors"] or 0)
            item["total_tokens"] = int(row["total_tokens"] or 0)
            item["prompt_tokens"] = int(row["prompt_tokens"] or 0)
            item["completion_tokens"] = int(row["completion_tokens"] or 0)
            item["cached_tokens"] = int(row["cached_tokens"] or 0)
            item["credits"] = round(float(row["credits"] or 0), 4)
            item["billed_cached"] = int(row["billed_cached"] or 0)
            item["billed_prompt"] = int(row["billed_prompt"] or 0)
            item["billed_count"] = int(row["billed_count"] or 0)
            item["first_token_total"] = int(row["ft_total"] or 0)
            item["first_token_count"] = int(row["ft_count"] or 0)
        trend = []
        total_first = 0
        total_first_count = 0
        for label in labels:
            item = series[label]
            total_first += item["first_token_total"]
            total_first_count += item["first_token_count"]
            trend.append(
                {
                    "day": label,
                    "requests": item["requests"],
                    "errors": item["errors"],
                    "total_tokens": item["total_tokens"],
                    "prompt_tokens": item["prompt_tokens"],
                    "completion_tokens": item["completion_tokens"],
                    "cached_tokens": item["cached_tokens"],
                    "credits": item["credits"],
                }
            )
        total_requests = sum(item["requests"] for item in series.values())
        total_errors = sum(item["errors"] for item in series.values())
        total_tokens = sum(item["total_tokens"] for item in series.values())
        prompt_tokens = sum(item["prompt_tokens"] for item in series.values())
        completion_tokens = sum(item["completion_tokens"] for item in series.values())
        cached_tokens = sum(item["cached_tokens"] for item in series.values())
        total_credits = round(sum(item["credits"] for item in series.values()), 4)
        # 命中率的分母只用账单查到的行
        billed_prompt = sum(item["billed_prompt"] for item in series.values())
        billed_cached = sum(item["billed_cached"] for item in series.values())
        billed_count = sum(item["billed_count"] for item in series.values())
        records = accounts.list()
        now = now_ts()
        active = sum(1 for row in records if row.status == STATUS_ACTIVE)
        cooldown = sum(1 for row in records if row.status == "cooldown")
        relogin = sum(
            1
            for row in records
            if row.status in {"relogin_required", "invalid"}
        )
        disabled = sum(1 for row in records if row.status == "disabled")
        expiring = sum(
            1
            for row in records
            if row.token_expires_at and now < row.token_expires_at <= now + 7 * 86400
        )
        sticky_sessions = 0
        try:
            with db.read() as conn:
                sticky_sessions = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM conversation_accounts "
                        "WHERE updated_at >= ?",
                        (now - config.conversation_affinity_ttl,),
                    ).fetchone()[0]
                )
        except Exception:
            sticky_sessions = 0
        return {
            "range": range,
            "range_days": days,
            "generated_at": now,
            "accounts": {
                "total": len(records),
                "active": active,
                "cooldown": cooldown,
                "expiring": expiring,
                "relogin": relogin,
                "disabled": disabled,
            },
            "usage": {
                "requests": total_requests,
                "errors": total_errors,
                "total_tokens": total_tokens,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "cached_tokens": cached_tokens,
                # 命中率只按账单查到的行算；查不到的行 cached 记 0，
                # 混进分母会得出偏低的假命中率
                "cache_hit_rate": (
                    round(billed_cached / billed_prompt * 100, 2)
                    if billed_prompt
                    else 0
                ),
                "billed_requests": billed_count,
                "credits": total_credits,
                "avg_first_token_ms": (
                    round(total_first / total_first_count, 1)
                    if total_first_count
                    else 0
                ),
                "success_rate": (
                    round((total_requests - total_errors) / total_requests * 100, 2)
                    if total_requests
                    else 100
                ),
            },
            "today": {
                "requests": int(today_row["requests"] or 0) if today_row else 0,
                "tokens": int(today_row["total_tokens"] or 0) if today_row else 0,
                "errors": int(today_row["errors"] or 0) if today_row else 0,
                "cached_tokens": (
                    int(today_row["cached_tokens"] or 0) if today_row else 0
                ),
                # 今日真实消耗：逐请求账单回查的累计，比按余额差推算准确
                "credits": (
                    round(float(today_row["credits"] or 0), 4) if today_row else 0.0
                ),
            },
            "trend": trend,
            "credits": {
                "available": None,
                "used_today": (
                    round(float(today_row["credits"] or 0), 4) if today_row else 0.0
                ),
                "changed": None,
                "supported": True,
            },
            "upstream": {
                "status": "正常" if active else "异常",
                "healthy_accounts": active,
                "cooldown_accounts": cooldown,
                "relogin_accounts": relogin,
                "sticky_sessions": sticky_sessions,
                "redis_mode": "noop",
            },
            "version": version,
        }

    @router.get("/models")
    async def models(refresh: int = 0, _: str = Depends(current_admin)) -> dict[str, Any]:
        merged: dict[str, dict[str, Any]] = {}
        records = [
            row
            for row in accounts.list()
            if row.status == STATUS_ACTIVE
        ]
        if refresh:
            # 刷新全部放到后台按错峰间隔进行；这里照常返回手头的目录
            maintenance.start_manual("catalogs", force=True)
        missing = False
        try:
            catalog = model_catalog_for("", False)
        except Exception:
            catalog = None
        catalogs = [catalog] if isinstance(catalog, dict) else []
        if not catalogs:
            missing = True
        for catalog in catalogs:
            groups = catalog.get("groups") or {}
            for channel, group in groups.items():
                if not isinstance(group, dict):
                    continue
                if config.global_ide:
                    if channel not in {"ide", "solo"}:
                        continue
                elif channel not in {"remote", "work", "ide", "solo"}:
                    continue
                for entry in group.get("models") or []:
                    if not isinstance(entry, dict):
                        continue
                    config_name = str(entry.get("config_name") or "")
                    if not config_name:
                        continue
                    # 通道前缀就是路由标记：ide- / solo- / work- …
                    model_id = f"{channel}-{config_name}"
                    key = model_id.lower()
                    item = merged.setdefault(
                        key,
                        {
                            "id": model_id,
                            "name": entry.get("display_name") or config_name,
                            "series": channel,
                            "channels": [],
                            "context_window": None,
                            "max_context": None,
                            "max_output": None,
                            "prompt_max_tokens": None,
                            "reasoning_levels": [],
                            "default_reasoning_level": "",
                            "multimodal": False,
                            "tools_supported": False,
                            "max_mode": False,
                            "account_count": 0,
                            "provider_models": [],
                            # Trae 目录里的计费倍率（model_entitlement_usage_cost
                            # 或 Web 目录的 consumption_rate），没有时为 None
                            "usage_cost": None,
                            "_accounts": set(),
                        },
                    )
                    if channel not in item["channels"]:
                        item["channels"].append(channel)
                    for field in ("context_window", "max_context", "max_output"):
                        value = entry.get(field)
                        if isinstance(value, (int, float)):
                            item[field] = max(item[field] or 0, int(value))
                    cost = entry.get("usage_cost")
                    if isinstance(cost, (int, float)) and cost > 0:
                        # 同一模型可能出现在多个通道，取最大的那个倍率
                        item["usage_cost"] = max(item["usage_cost"] or 0, float(cost))
                    for variant in entry.get("variants") or []:
                        if not isinstance(variant, dict):
                            continue
                        prompt_max = variant.get("prompt_max_tokens")
                        if isinstance(prompt_max, (int, float)):
                            item["prompt_max_tokens"] = max(
                                item["prompt_max_tokens"] or 0, int(prompt_max)
                            )
                        provider = variant.get("model_name")
                        if provider and provider not in item["provider_models"]:
                            item["provider_models"].append(str(provider))
                    reasoning = entry.get("reasoning") or {}
                    for level in reasoning.get("levels") or []:
                        if level not in item["reasoning_levels"]:
                            item["reasoning_levels"].append(str(level))
                    if not item["default_reasoning_level"]:
                        item["default_reasoning_level"] = str(
                            reasoning.get("default") or ""
                        )
                    item["multimodal"] = bool(
                        item["multimodal"] or entry.get("multimodal")
                    )
                    item["max_mode"] = bool(
                        item["max_mode"] or entry.get("max_mode")
                    )
                    if channel in {"ide", "solo"}:
                        item["tools_supported"] = True
        models = []
        for item in merged.values():
            item.pop("_accounts", None)
            # 目录是全局快照，所有活跃账号都能用这些模型
            item["account_count"] = len(records)
            models.append(item)
        models.sort(key=lambda item: item["id"].lower())
        if missing and records:
            # 一份快照都没有（通常是刚部署）：后台用轮询到的账号拉一次
            maintenance.start_manual("catalogs")
        fetched_at = 0
        for catalog in catalogs:
            fetched_at = max(fetched_at, int(catalog.get("fetched_at") or 0))
        return {
            "models": models,
            "fetched_at": fetched_at or now_ts(),
            "loading": missing,
        }

    @router.get("/logs")
    def logs(
        range: str = "1d",
        limit: int = 50,
        offset: int = 0,
        key: str = "",
        model: str = "",
        ip: str = "",
        request_id: str = "",
        errors: bool = False,
        success: bool = False,
        billing_type: str = "",
        charge_type: str = "",
        _: str = Depends(current_admin),
    ) -> dict[str, Any]:
        days = _parse_range(range, 1)
        since = int(time.time()) - days * 86400
        clauses = ["created_at >= ?"]
        values: list[Any] = [since]
        if key:
            clauses.append("api_key_id = ?")
            values.append(key)
        if model:
            clauses.append("model LIKE ?")
            values.append(f"%{model}%")
        if ip:
            clauses.append("source_ip LIKE ?")
            values.append(f"%{ip}%")
        if request_id:
            clauses.append("request_id = ?")
            values.append(request_id)
        if errors:
            clauses.append("(status >= 400 OR error <> '')")
        if success:
            clauses.append("(status >= 200 AND status < 400 AND error = '')")
        if billing_type:
            clauses.append("billing_type = ?")
            values.append(billing_type)
        if charge_type == "image":
            clauses.append("endpoint = ?")
            values.append(media_gen.IMAGE_ENDPOINT)
        elif charge_type == "video":
            clauses.append("endpoint = ?")
            values.append(media_gen.VIDEO_ENDPOINT)
        elif charge_type == "text":
            clauses.append("endpoint NOT IN (?, ?)")
            values.extend([media_gen.IMAGE_ENDPOINT, media_gen.VIDEO_ENDPOINT])
        where = " WHERE " + " AND ".join(clauses)
        limit = max(1, min(200, int(limit)))
        offset = max(0, int(offset))
        with db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM usage_events" + where
                + " ORDER BY id DESC LIMIT ? OFFSET ?",
                (*values, limit, offset),
            ).fetchall()
            total = int(
                conn.execute(
                    "SELECT COUNT(*) FROM usage_events" + where, tuple(values)
                ).fetchone()[0]
            )
        account_labels = {row.id: (row.label or row.username) for row in accounts.list()}
        items = []
        for row in rows:
            items.append(
                {
                    "id": int(row["id"]),
                    "request_id": row["request_id"],
                    "time": int(row["created_at"]),
                    "key_id": row["api_key_id"],
                    "ip": row["source_ip"] if "source_ip" in row.keys() else "",
                    "account_id": row["account_id"],
                    "account_label": account_labels.get(row["account_id"])
                    or row["account_id"],
                    "endpoint": row["endpoint"],
                    "model": row["model"],
                    "reasoning_effort": (
                        row["reasoning_effort"]
                        if "reasoning_effort" in row.keys()
                        else ""
                    ),
                    "context_window": (
                        int(row["context_window"] or 0)
                        if "context_window" in row.keys()
                        else 0
                    ),
                    "first_token_ms": int(row["first_token_ms"] or 0),
                    "total_ms": int(row["latency_ms"] or 0),
                    # 账单回查补上的真实值：0 表示还没查到或确实没有
                    "credits": (
                        round(float(row["credits"]), 4)
                        if "credits" in row.keys() and row["credits"]
                        else None
                    ),
                    "cached_tokens": (
                        int(row["cached_tokens"] or 0)
                        if "cached_tokens" in row.keys()
                        else 0
                    ),
                    "prompt_tokens": int(row["prompt_tokens"] or 0),
                    "completion_tokens": int(row["completion_tokens"] or 0),
                    "total_tokens": int(row["total_tokens"] or 0),
                    "status": int(row["status"] or 0),
                    # 本轮是否带工具、是否真的产出了工具调用
                    "tools_used": (
                        bool(row["tools_used"])
                        if "tools_used" in row.keys()
                        else False
                    ),
                    "tool_calls": (
                        int(row["tool_calls"] or 0)
                        if "tool_calls" in row.keys()
                        else 0
                    ),
                    # 实际通道：native=原生工具，raw/web=文本桥；旧日志为空
                    "transport": (
                        str(row["transport"] or "")
                        if "transport" in row.keys()
                        else ""
                    ),
                    # 输出额度耗尽时丢弃了残缺工具调用（行为不变，仅可观测）
                    "truncated": (
                        bool(row["truncated"])
                        if "truncated" in row.keys()
                        else False
                    ),
                    "billing_type": (
                        row["billing_type"]
                        if "billing_type" in row.keys() and row["billing_type"]
                        else (
                            "bill"
                            if "billing_ok" in row.keys() and row["billing_ok"]
                            else "unknown"
                        )
                    ),
                    "charge_type": (
                        "image"
                        if row["endpoint"] == media_gen.IMAGE_ENDPOINT
                        else "video"
                        if row["endpoint"] == media_gen.VIDEO_ENDPOINT
                        else "text"
                    ),
                    "error_code": row["error"] or "",
                }
            )
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    @router.delete("/logs")
    def clear_logs(_: str = Depends(current_admin)) -> dict[str, Any]:
        removed = api_keys.purge_events(int(time.time()) + 1)
        return {"ok": True, "removed": removed}

    @router.get("/instance")
    def instance(_: str = Depends(current_admin)) -> dict[str, Any]:
        records = accounts.list()
        return {
            "version": version,
            "started_at": started_at,
            "uptime_seconds": max(0, int(time.time()) - started_at),
            "mode": "async",
            "pid": os.getpid(),
            "workers": max(1, int(getattr(config, "workers", 1) or 1)),
            "leader": bool(getattr(coordinator, "is_leader", False)),
            "boot_id": boot_id,
            "accounts": len(records),
            "active_accounts": sum(
                1 for row in records if row.status == STATUS_ACTIVE
            ),
            "database": str(config.db_path),
            "locked": True,
        }

    @router.get("/concurrency")
    def concurrency(_: str = Depends(current_admin)) -> dict[str, Any]:
        records = accounts.list()
        return {
            "default_limit": config.default_concurrency,
            "accounts": {
                row.id: {
                    "active": account_router.inflight(row.id),
                    "limit": row.concurrency_limit,
                }
                for row in records
            },
            "updated_at": now_ts(),
            "version": version,
        }

    # 这两个接口要启动后台任务，必须跑在事件循环里，所以是 async
    @router.get("/credits")
    async def credits(
        refresh: int = 0,
        pool_id: str = "",
        account_id: str = "",
        _: str = Depends(current_admin),
    ) -> dict[str, Any]:
        return all_credits(bool(refresh), pool_id, account_id)

    @router.post("/credits")
    async def refresh_credits(
        pool_id: str = "",
        account_id: str = "",
        _: str = Depends(current_admin),
    ) -> dict[str, Any]:
        return all_credits(True, pool_id, account_id)

    @router.get("/credits/history")
    def credit_history(
        range: str = "week", _: str = Depends(current_admin)
    ) -> dict[str, Any]:
        start, end = _calendar_range(range)
        labels = [
            (start + dt.timedelta(days=offset)).isoformat()
            for offset in builtins.range((end - start).days + 1)
        ]
        income = {label: 0.0 for label in labels}
        expense = {label: 0.0 for label in labels}
        # 按本地日零点起算；此前用 now 作下限，range=today 时几乎过滤掉全部记录
        since = int(dt.datetime.combine(start, dt.time.min).timestamp())
        start_day = start.isoformat()
        with db.read() as conn:
            # 支出用逐请求账单回查的真实扣费，比按每日余额差推算准确：
            # 余额差受签到、充值、并发请求影响，算不准单日消耗。
            # 读每日汇总，避免调用日志被裁到 10000 条后历史支出消失。
            rows = conn.execute(
                "SELECT day, credits AS amount FROM usage_daily "
                "WHERE day >= ? ORDER BY day",
                (start_day,),
            ).fetchall()
            for row in rows:
                if str(row["day"]) in expense:
                    expense[str(row["day"])] = round(
                        float(row["amount"] or 0), 4
                    )
            rows = conn.execute(
                "SELECT date(created_at, 'unixepoch', 'localtime') AS day, "
                "SUM(amount) AS amount FROM credit_events "
                "WHERE created_at >= ? GROUP BY day",
                (since,),
            ).fetchall()
            for row in rows:
                if str(row["day"]) in income:
                    income[str(row["day"])] = float(row["amount"] or 0)
        series = []
        total_income = 0.0
        total_expense = 0.0
        for label in labels:
            net = income[label] - expense[label]
            total_income += income[label]
            total_expense += expense[label]
            series.append(
                {
                    "date": label,
                    "income": round(income[label], 2),
                    "expense": round(expense[label], 2),
                    "net": round(net, 2),
                }
            )
        return {
            "range": range,
            "range_days": len(labels),
            "series": series,
            "totals": {
                "income": round(total_income, 2),
                "expense": round(total_expense, 2),
                "net": round(total_income - total_expense, 2),
            },
            "supported": True,
        }

    @router.get("/usage/history")
    def usage_history(
        range: str = "week", _: str = Depends(current_admin)
    ) -> dict[str, Any]:
        """本周 / 本月的 Token 与积分消耗，按天铺满自然周期。

        与积分收支同一套区间口径，读每日汇总表，调用日志被裁剪也不影响。
        """

        start, end = _calendar_range(range)
        labels = [
            (start + dt.timedelta(days=offset)).isoformat()
            for offset in builtins.range((end - start).days + 1)
        ]
        series: dict[str, dict[str, Any]] = {
            label: {
                "date": label,
                "requests": 0,
                "errors": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "tokens": 0,
                "credits": 0.0,
                "first_token_total": 0,
                "first_token_count": 0,
                "billed_cached": 0,
                "billed_prompt": 0,
                "billed_count": 0,
            }
            for label in labels
        }
        with db.read() as conn:
            rows = conn.execute(
                "SELECT day, requests, errors, prompt_tokens, completion_tokens, "
                "total_tokens, credits, first_token_total, first_token_count, "
                "billed_cached, billed_prompt, billed_count FROM usage_daily "
                "WHERE day >= ? AND day <= ? ORDER BY day",
                (start.isoformat(), end.isoformat()),
            ).fetchall()
        for row in rows:
            item = series.get(str(row["day"]))
            if not item:
                continue
            item["requests"] = int(row["requests"] or 0)
            item["errors"] = int(row["errors"] or 0)
            item["prompt_tokens"] = int(row["prompt_tokens"] or 0)
            item["completion_tokens"] = int(row["completion_tokens"] or 0)
            item["tokens"] = int(row["total_tokens"] or 0)
            item["credits"] = round(float(row["credits"] or 0), 4)
            item["first_token_total"] = int(row["first_token_total"] or 0)
            item["first_token_count"] = int(row["first_token_count"] or 0)
            item["billed_cached"] = int(row["billed_cached"] or 0)
            item["billed_prompt"] = int(row["billed_prompt"] or 0)
            item["billed_count"] = int(row["billed_count"] or 0)
        items = [series[label] for label in labels]
        return {
            "range": range,
            "range_days": len(labels),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "series": items,
            "totals": {
                "requests": sum(item["requests"] for item in items),
                "errors": sum(item["errors"] for item in items),
                "prompt_tokens": sum(item["prompt_tokens"] for item in items),
                "completion_tokens": sum(
                    item["completion_tokens"] for item in items
                ),
                "tokens": sum(item["tokens"] for item in items),
                "credits": round(sum(item["credits"] for item in items), 4),
                "first_token_total": sum(
                    item["first_token_total"] for item in items
                ),
                "first_token_count": sum(
                    item["first_token_count"] for item in items
                ),
                # 缓存命中率只看账单已回查的请求，未知的不能混进分母
                "billed_cached": sum(item["billed_cached"] for item in items),
                "billed_prompt": sum(item["billed_prompt"] for item in items),
                "billed_count": sum(item["billed_count"] for item in items),
            },
        }

    @router.post("/activity/checkin/account")
    async def checkin_account(
        body: CheckinBody, _: str = Depends(current_admin)
    ) -> dict[str, Any]:
        account = accounts.get(body.account_id)
        if not account:
            return {
                "account_id": body.account_id,
                "account_label": "",
                "ok": False,
                "already": False,
                "claimed": False,
                "rate_limited": False,
                "code": 0,
                "message": "account not found",
            }
        result = await checkin.run(account)
        # 单个账号签到成功后也立刻补一次积分校准
        if result.get("claimed") or result.get("already"):
            try:
                maintenance.start_manual("credits", only={account.id})
            except Exception:
                pass
        return result

    @router.get("/checkin/auto")
    def checkin_auto(_: str = Depends(current_admin)) -> dict[str, Any]:
        return checkin_service.AutoCheckin(checkin).status()

    @router.get("/checkin/today")
    def checkin_today(_: str = Depends(current_admin)) -> dict[str, Any]:
        """今天已有签到记录的账号，账号页据此显示已签并跳过重复签到。"""
        return {
            "ok": True,
            "day": dt.date.today().isoformat(),
            "signed": checkin.signed_today_ids(),
        }

    @router.post("/accounts/refresh-all")
    async def refresh_all(
        pool_id: str = "", _: str = Depends(current_admin)
    ) -> dict[str, Any]:
        # 在后台逐个刷新令牌、资料和积分，账号之间按设置的间隔错峰
        started = maintenance.start_manual("sync", only=pool_scope(pool_id))
        return {
            "ok": True,
            "success": True,
            "started": started,
            "running": True,
        }

    @router.get("/maintenance")
    def maintenance_status(_: str = Depends(current_admin)) -> dict[str, Any]:
        return maintenance.status()

    @router.patch("/settings")
    def patch_settings(
        body: SettingsPatchBody, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        changed: list[str] = []
        values = body.values or {}
        allowed = {
            "default_concurrency",
            "account_max_concurrency",
            "account_cooldown",
            "account_cooldown_seconds",
            "account_failover_limit",
            "min_account_credits",
            "prefer_expiring_credits",
            "refresh_device_info",
            "token_refresh_enabled",
            "session_credit_share",
            "native_interval",
            "native_retries",
            "first_token_timeout",
            "billing_window_seconds",
            "billing_scan_seconds",
            "model_catalog_ttl",
            "refresh_interval",
            "reasoning_as_content",
            "strict_tool_args",
            "native_early_tool_header",
            "global_ide",
            "models_list_ide",
            "models_list_solo",
            "models_list_remote",
            "models_list_work",
            "native_tools",
            "native_v5",
            "auto_update",
            "auto_update_scope",
            "prewarm_catalogs",
            "fingerprint_clean",
            "max_request_bytes",
            "tool_result_max_chars",
            "history_max_chars",
            "history_max_messages",
            "native_history_ratio",
            "text_history_ratio",
            "model_gateway",
            "web_api_base",
            "checkin_auto",
            "checkin_auto_time",
            "checkin_ungrouped",
            "account_stagger_seconds",
            "account_jitter_seconds",
            "token_refresh_margin_hours",
            "keepalive_time",
            "credit_refresh_times",
            "catalog_refresh_time",
            # 版本号与各通道版本码：上游把 VersionCode 当模型配置分区键，
            # 所以按通道分开配置，0 或留空表示该通道不发版本码头。
            "ide_version",
            "ide_version_code",
            "solo_version_code",
            "remote_version_code",
            "work_version_code",
        }
        unknown = [key for key in values if key not in allowed]
        if unknown:
            raise HTTPException(
                status_code=400, detail=f"settings_not_writable: {unknown[0]}"
            )
        # 先把数值项统一转换，坏值直接 400；否则会在中途抛 ValueError，
        # 表现为 500，且前面的项已经被部分应用。
        int_keys = {
            "default_concurrency",
            "account_max_concurrency",
            "account_cooldown",
            "account_cooldown_seconds",
            "account_failover_limit",
            "first_token_timeout",
            "billing_window_seconds",
            "billing_scan_seconds",
            "model_catalog_ttl",
            "refresh_interval",
            "max_request_bytes",
            "tool_result_max_chars",
            "history_max_chars",
            "history_max_messages",
            "account_stagger_seconds",
            "account_jitter_seconds",
            "token_refresh_margin_hours",
            "native_retries",
        }
        float_keys = {
            "min_account_credits",
            "session_credit_share",
            "native_interval",
            "native_history_ratio",
            "text_history_ratio",
        }
        for key, value in list(values.items()):
            try:
                if key in int_keys:
                    values[key] = int(value)
                elif key in float_keys:
                    values[key] = float(value)
            except (TypeError, ValueError) as exc:
                raise HTTPException(
                    status_code=400, detail=f"{key} 需要数值"
                ) from exc
        # 时间类同样先校验再应用，避免中途 400 时前面的项已写入
        time_keys = {
            "keepalive_time",
            "catalog_refresh_time",
        }
        for key, value in list(values.items()):
            if key == "checkin_auto_time":
                text = (
                    ""
                    if value in (None, "")
                    else checkin_service.normalize_time(value)
                )
                if not text:
                    raise HTTPException(
                        status_code=400, detail="签到时刻需写成 HH:MM，例如 09:00"
                    )
                values[key] = text
            elif key in time_keys:
                text = (
                    ""
                    if value in (None, "")
                    else checkin_service.normalize_time(value)
                )
                if value not in (None, "") and not text:
                    raise HTTPException(
                        status_code=400, detail="时刻需写成 HH:MM，留空表示关闭"
                    )
                values[key] = text
            elif key == "credit_refresh_times":
                slots = maintenance_service.normalize_times(value)
                if value not in (None, "") and not slots:
                    raise HTTPException(
                        status_code=400,
                        detail="积分刷新时刻需写成 HH:MM，多个用逗号隔开",
                    )
                values[key] = ",".join(slots)
        for key, value in values.items():
            if key in {"default_concurrency", "account_max_concurrency"}:
                number = max(1, int(value))
                config.default_concurrency = number
                accounts.default_concurrency = number
                values[key] = number
                for record in accounts.list():
                    accounts.set_concurrency(record.id, number)
            elif key in {"account_cooldown", "account_cooldown_seconds"}:
                number = max(30, int(value))
                config.account_cooldown = number
                account_router.cooldown = number
                values[key] = number
            elif key == "account_failover_limit":
                max_failover = max(0, len(accounts.list()) - 1)
                config.account_failover_limit = max(
                    0, min(max_failover, int(value))
                )
                values[key] = config.account_failover_limit
            elif key == "min_account_credits":
                # 余额低于闸值的账号不接新请求；0 表示不限制
                config.min_account_credits = max(0.0, min(1e9, float(value)))
                account_router.min_credits = config.min_account_credits
                values[key] = config.min_account_credits
            elif key == "prefer_expiring_credits":
                # 临期优先：新对话先花 14 天内会过期的积分
                config.prefer_expiring_credits = bool(value)
                account_router.prefer_expiring = config.prefer_expiring_credits
                values[key] = config.prefer_expiring_credits
            elif key == "refresh_device_info":
                # 关闭后所有续期走旧接口，适合原生续期反复失败的账号
                config.refresh_device_info = bool(value)
                refresher.use_device_info = config.refresh_device_info
                values[key] = config.refresh_device_info
            elif key == "token_refresh_enabled":
                # 全局续期开关：关闭后所有账号都不再自动换新令牌
                config.token_refresh_enabled = bool(value)
                refresher.enabled = config.token_refresh_enabled
                values[key] = config.token_refresh_enabled
            elif key == "session_credit_share":
                # 页面按百分比填写，内部按 0-1 比例使用与持久化
                percent = max(0.0, min(100.0, float(value)))
                share = round(percent / 100.0, 4)
                config.account_rotation_credit_share = share
                account_router.rotation_credit_share = share
                values[key] = share
            elif key == "native_interval":
                # 原生通道单账号最小发起间隔，防上游按突发频率限流
                config.native_interval = max(0.0, min(120.0, float(value)))
                values[key] = config.native_interval
            elif key == "native_retries":
                # 原生通道瞬时故障重试次数，0 表示失败即回退文本通道
                config.native_retries = max(0, min(10, int(value)))
                values[key] = config.native_retries
            elif key == "first_token_timeout":
                config.first_token_timeout = max(10, min(600, int(value)))
                values[key] = config.first_token_timeout
            elif key == "billing_window_seconds":
                # 账单结算窗口：原生轮询与文本补查的总等待秒数
                config.billing_window_seconds = max(30, min(900, int(value)))
                values[key] = config.billing_window_seconds
            elif key == "billing_scan_seconds":
                # 轮询间隔：多久查一次上游账单，也是未结算兜底估算的扫描间隔
                config.billing_scan_seconds = max(1, min(600, int(value)))
                values[key] = config.billing_scan_seconds
            elif key == "model_catalog_ttl":
                number = max(10, int(value))
                config.model_catalog_ttl = number
                catalog_cache.ttl = number
                values[key] = number
            elif key == "refresh_interval":
                config.refresh_interval = max(30, int(value))
                refresher.interval = config.refresh_interval
                values[key] = config.refresh_interval
            elif key == "max_request_bytes":
                config.max_request_bytes = max(1024, int(value))
                values[key] = config.max_request_bytes
            elif key == "tool_result_max_chars":
                config.tool_result_max_chars = max(
                    1000, min(1_000_000, int(value))
                )
                values[key] = config.tool_result_max_chars
            elif key == "history_max_chars":
                number = max(0, int(value))
                config.history_max_chars = (
                    0 if number == 0 else max(10_000, min(10_000_000, number))
                )
                values[key] = config.history_max_chars
            elif key == "history_max_messages":
                config.history_max_messages = max(0, min(1000, int(value)))
                values[key] = config.history_max_messages
            elif key in {"native_history_ratio", "text_history_ratio"}:
                # 历史预算占模型输入上限的比例；0 表示不主动裁剪
                ratio = max(0.0, min(1.0, float(value)))
                setattr(config, key, round(ratio, 4))
                values[key] = getattr(config, key)
            elif key == "global_ide":
                config.global_ide = bool(value)
            elif key == "native_tools":
                config.native_tools = bool(value)
            elif key == "native_v5":
                config.native_v5 = bool(value)
            elif key in {
                "reasoning_as_content",
                "strict_tool_args",
                "native_early_tool_header",
                "models_list_ide",
                "models_list_solo",
                "models_list_remote",
                "models_list_work",
                "prewarm_catalogs",
                "fingerprint_clean",
            }:
                setattr(config, key, bool(value))
            elif key == "model_gateway":
                config.model_gateway = str(value).rstrip("/")
            elif key == "web_api_base":
                config.web_api_base = str(value).rstrip("/")
            elif key == "checkin_auto":
                config.checkin_auto = bool(value)
                values[key] = config.checkin_auto
            elif key == "checkin_auto_time":
                config.checkin_auto_time = str(value)
                values[key] = config.checkin_auto_time
            elif key == "checkin_ungrouped":
                config.checkin_ungrouped = bool(value)
                values[key] = config.checkin_ungrouped
            elif key == "auto_update":
                config.auto_update = bool(value)
                values[key] = config.auto_update
            elif key == "auto_update_scope":
                # 自动更新只认「仅补丁」和「补丁和小版本」，大版本留给手动的一键更新
                text = str(value or "").strip().lower()
                if text not in update_service.AUTO_UPDATE_SCOPES:
                    raise HTTPException(
                        status_code=400,
                        detail="自动更新的范围只能是 patch 或 minor",
                    )
                config.auto_update_scope = text
                values[key] = text
            elif key in {"account_stagger_seconds", "account_jitter_seconds"}:
                upper = 600 if key == "account_stagger_seconds" else 3600
                setattr(config, key, max(0, min(upper, int(value))))
                values[key] = getattr(config, key)
            elif key == "token_refresh_margin_hours":
                hours = int(value)
                if not 1 <= hours <= 24 * 14:
                    raise HTTPException(
                        status_code=400, detail="令牌刷新提前量需在 1 到 336 小时之间"
                    )
                config.token_refresh_margin_hours = hours
                config.refresh_window = hours * 3600
                refresher.refresh_window = config.refresh_window
                values[key] = hours
            elif key == "keepalive_time":
                # 留空表示关闭对应的定时任务
                text = "" if value in (None, "") else checkin_service.normalize_time(value)
                if value not in (None, "") and not text:
                    raise HTTPException(
                        status_code=400, detail="时刻需写成 HH:MM，留空表示关闭"
                    )
                setattr(config, key, text)
                values[key] = text
            elif key == "credit_refresh_times":
                slots = maintenance_service.normalize_times(value)
                if value not in (None, "") and not slots:
                    raise HTTPException(
                        status_code=400,
                        detail="积分刷新时刻需写成 HH:MM，多个用逗号隔开",
                    )
                config.credit_refresh_times = ",".join(slots)
                values[key] = config.credit_refresh_times
            elif key == "catalog_refresh_time":
                text = "" if value in (None, "") else checkin_service.normalize_time(value)
                if value not in (None, "") and not text:
                    raise HTTPException(
                        status_code=400, detail="时刻需写成 HH:MM，留空表示关闭"
                    )
                config.catalog_refresh_time = text
                values[key] = text
            elif key in {
                "ide_version",
                "ide_version_code",
                "solo_version_code",
                "remote_version_code",
                "work_version_code",
            }:
                text = str(value or "").strip()
                if key == "ide_version":
                    if text and not (text.replace(".", "").isdigit() and "." in text):
                        raise HTTPException(
                            status_code=400, detail="版本号需写成 3.4.38 这种格式"
                        )
                elif text and not text.isdigit():
                    raise HTTPException(
                        status_code=400,
                        detail="版本码只能填数字；0 或留空表示该通道不发版本码头",
                    )
                setattr(config, key, text)
                values[key] = text
                if key.endswith("version_code"):
                    # 目录快照是按版本码分区抓的，换了版本码必须作废重抓，
                    # 否则旧快照里的 __max 变体在新分区不存在，会一律 model unknown。
                    catalog_cache.invalidate()
                    try:
                        maintenance.start_manual("catalogs")
                    except Exception:
                        pass
            changed.append(key)
        persist_map = {
            "account_max_concurrency": "default_concurrency",
            "account_cooldown_seconds": "account_cooldown",
            # 页面填百分比，落库与配置统一用 0-1 比例
            "session_credit_share": "account_rotation_credit_share",
        }
        persist_keys = {
            "global_ide",
            "models_list_ide",
            "models_list_solo",
            "models_list_remote",
            "models_list_work",
            "ide_version",
            "ide_version_code",
            "solo_version_code",
            "remote_version_code",
            "work_version_code",
            "native_tools",
            "native_v5",
            "auto_update",
            "auto_update_scope",
            "default_concurrency",
            "account_cooldown",
            "account_failover_limit",
            "min_account_credits",
            "prefer_expiring_credits",
            "refresh_device_info",
            "token_refresh_enabled",
            "native_interval",
            "native_retries",
            "account_rotation_credit_share",
            "first_token_timeout",
            "billing_window_seconds",
            "billing_scan_seconds",
            "model_catalog_ttl",
            "refresh_interval",
            "reasoning_as_content",
            "strict_tool_args",
            "native_early_tool_header",
            "prewarm_catalogs",
            "fingerprint_clean",
            "max_request_bytes",
            "tool_result_max_chars",
            "history_max_chars",
            "history_max_messages",
            "native_history_ratio",
            "text_history_ratio",
            "model_gateway",
            "web_api_base",
            "checkin_auto",
            "checkin_auto_time",
            "checkin_ungrouped",
            "account_stagger_seconds",
            "account_jitter_seconds",
            "token_refresh_margin_hours",
            "keepalive_time",
            "credit_refresh_times",
            "catalog_refresh_time",
        }
        for key in changed:
            target = persist_map.get(key, key)
            if target in persist_keys:
                db.set_setting("config:" + target, json.dumps(values[key]))
        if changed:
            # 多 worker：配置版本号变化后，其他 worker 的同步循环会重新应用设置
            db.set_setting("config:__revision", uuid.uuid4().hex)
            admin.audit(user_id, "settings_update", ",".join(changed))
        return {
            "ok": True,
            "success": True,
            "changed": changed,
            "persisted": True,
            "settings": settings_payload(),
        }

    @router.get("/features/model-aliases")
    def model_aliases(_: str = Depends(current_admin)) -> dict[str, Any]:
        items = features.list_entries()
        return {"ok": True, "items": items, "count": len(items)}

    @router.post("/features/model-aliases")
    def save_model_aliases(
        body: ModelAliasesBody, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        try:
            items = features.save(db, body.items)
        except features.AliasError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        admin.audit(user_id, "feature_model_aliases", f"{len(items)} aliases")
        return {"ok": True, "items": items, "count": len(items)}

    @router.get("/features/fingerprint-rules")
    def fingerprint_rules(_: str = Depends(current_admin)) -> dict[str, Any]:
        return {"ok": True, "enabled": bool(config.fingerprint_clean), **fingerprint.list_rules()}

    @router.post("/features/fingerprint-rules")
    def save_fingerprint_rules(
        body: FingerprintRulesBody, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        try:
            data = fingerprint.save(db, body.items)
        except fingerprint.RuleError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        admin.audit(user_id, "feature_fingerprint_rules", f"{len(data['custom'])} rules")
        return {"ok": True, "enabled": bool(config.fingerprint_clean), **data}

    @router.post("/features/media/upload")
    async def media_upload(
        request: Request,
        kind: str = "image",
        user_id: str = Depends(current_admin),
    ) -> dict[str, Any]:
        try:
            info = media.save_upload(kind, await request.body())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        admin.audit(user_id, "feature_media_upload", f"{kind} {info['id']}")
        return {"ok": True, **info}

    @router.get("/features/media/stats")
    def media_stats(_: str = Depends(current_admin)) -> dict[str, Any]:
        stats = media.store.stats()
        return {
            "ok": True,
            "image": stats.get(
                "image", {"count": 0, "succeeded": 0, "failed": 0, "bytes": 0}
            ),
            "video": stats.get(
                "video", {"count": 0, "succeeded": 0, "failed": 0, "bytes": 0}
            ),
        }

    @router.get("/features/image-generation")
    def image_generation_history(
        page: int = 1,
        page_size: int = 24,
        q: str = "",
        status: str = "",
        _: str = Depends(current_admin),
    ) -> dict[str, Any]:
        size = max(1, min(100, page_size))
        current = max(1, page)
        items = [
            media.public(item)
            for item in media.store.list(
                "image", limit=size, offset=(current - 1) * size, query=q, status=status
            )
        ]
        total = media.store.count("image", query=q, status=status)
        return {
            "ok": True,
            "items": items,
            "count": len(items),
            "total": total,
            "page": current,
            "page_size": size,
        }

    @router.post("/features/image-generation")
    async def image_generation_start(
        body: ImageGenerationBody, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        prompt = body.prompt.strip()
        if not prompt:
            raise HTTPException(status_code=400, detail="提示词不能为空")
        size = media_gen.normalize_image_size(body.size)
        size_error = media_gen.image_size_error(size)
        if size_error:
            raise HTTPException(status_code=400, detail=size_error)
        if len(body.reference_ids) > media_gen.MAX_IMAGE_REFS:
            raise HTTPException(status_code=400, detail="最多上传 2 张参考图")
        if size == media_gen.IMAGE_STANDARD_SIZE and (
            body.watermark or body.reference_ids
        ):
            raise HTTPException(
                status_code=400, detail="标准 1024×1024 不支持参考图或水印，请选择高清尺寸"
            )
        try:
            job = media.start_image(
                prompt,
                size,
                watermark=body.watermark,
                reference_ids=body.reference_ids,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        admin.audit(user_id, "feature_image_generate", job["id"])
        return {"ok": True, "job": media.public(job)}

    @router.get("/features/video-generation")
    def video_generation_history(
        page: int = 1,
        page_size: int = 24,
        q: str = "",
        status: str = "",
        _: str = Depends(current_admin),
    ) -> dict[str, Any]:
        size = max(1, min(100, page_size))
        current = max(1, page)
        items = [
            media.public(item)
            for item in media.store.list(
                "video", limit=size, offset=(current - 1) * size, query=q, status=status
            )
        ]
        total = media.store.count("video", query=q, status=status)
        return {
            "ok": True,
            "items": items,
            "count": len(items),
            "total": total,
            "page": current,
            "page_size": size,
        }

    @router.post("/features/video-generation")
    async def video_generation_start(
        body: VideoGenerationBody, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        prompt = body.prompt.strip()
        if not prompt:
            raise HTTPException(status_code=400, detail="提示词不能为空")
        resolution = body.resolution.strip()
        ratio = body.ratio.strip()
        if resolution not in media_gen.VIDEO_RESOLUTIONS:
            raise HTTPException(status_code=400, detail="不支持的视频分辨率")
        if ratio not in media_gen.VIDEO_RATIOS:
            raise HTTPException(status_code=400, detail="不支持的视频比例")
        if int(body.duration) not in media_gen.VIDEO_DURATIONS:
            raise HTTPException(status_code=400, detail="不支持的视频时长")
        if len(body.reference_image_ids) > media_gen.MAX_VIDEO_REFS:
            raise HTTPException(status_code=400, detail="最多上传 2 张参考图")
        try:
            job = media.start_video(
                prompt,
                resolution,
                ratio,
                int(body.duration),
                watermark=body.watermark,
                image_ids=body.reference_image_ids,
                video_id=body.reference_video_id,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        admin.audit(user_id, "feature_video_generate", job["id"])
        return {"ok": True, "job": media.public(job)}

    def _media_response(path: Any) -> FileResponse:
        suffix = path.suffix.lower()
        media_type = (
            "video/mp4"
            if suffix == ".mp4"
            else "image/png"
            if suffix == ".png"
            else "image/jpeg"
        )
        return FileResponse(
            path,
            media_type=media_type,
            headers={"Cache-Control": "private, max-age=3600"},
        )

    @router.get("/features/media/{job_id}")
    def media_file(job_id: str, _: str = Depends(current_admin)) -> Any:
        path = media.media_path(job_id)
        if path is None:
            raise HTTPException(status_code=404, detail="文件不存在")
        return _media_response(path)

    @router.get("/features/media/{job_id}/poster")
    def media_poster(job_id: str, _: str = Depends(current_admin)) -> Any:
        path = media.media_path(job_id, poster=True)
        if path is None:
            raise HTTPException(status_code=404, detail="封面不存在")
        return _media_response(path)

    def _delete_media(kind: str, job_id: str, user_id: str) -> dict[str, Any]:
        job = media.store.get(job_id)
        if not job or job.get("kind") != kind:
            raise HTTPException(status_code=404, detail="记录不存在")
        if job.get("status") in {"queued", "running"}:
            raise HTTPException(status_code=409, detail="生成中的任务不能删除")
        media.delete(job_id)
        admin.audit(user_id, f"feature_{kind}_delete", job_id)
        return {"ok": True}

    def _cancel_media(kind: str, job_id: str, user_id: str) -> dict[str, Any]:
        job = media.store.get(job_id)
        if not job or job.get("kind") != kind:
            raise HTTPException(status_code=404, detail="记录不存在")
        job = media.cancel(job_id)
        admin.audit(user_id, f"feature_{kind}_cancel", job_id)
        return {"ok": True, "job": media.public(job) if job else None}

    def _retry_media(kind: str, job_id: str, user_id: str) -> dict[str, Any]:
        job = media.store.get(job_id)
        if not job or job.get("kind") != kind:
            raise HTTPException(status_code=404, detail="记录不存在")
        try:
            created = media.retry(job_id)
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        admin.audit(user_id, f"feature_{kind}_retry", created["id"])
        return {"ok": True, "job": media.public(created)}

    @router.post("/features/image-generation/{job_id}/cancel")
    async def image_generation_cancel(
        job_id: str, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        return _cancel_media("image", job_id, user_id)

    @router.post("/features/video-generation/{job_id}/cancel")
    async def video_generation_cancel(
        job_id: str, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        return _cancel_media("video", job_id, user_id)

    @router.post("/features/image-generation/{job_id}/retry")
    async def image_generation_retry(
        job_id: str, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        return _retry_media("image", job_id, user_id)

    @router.post("/features/video-generation/{job_id}/retry")
    async def video_generation_retry(
        job_id: str, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        return _retry_media("video", job_id, user_id)

    @router.delete("/features/image-generation/{job_id}")
    def image_generation_delete(
        job_id: str, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        return _delete_media("image", job_id, user_id)

    @router.delete("/features/video-generation/{job_id}")
    def video_generation_delete(
        job_id: str, user_id: str = Depends(current_admin)
    ) -> dict[str, Any]:
        return _delete_media("video", job_id, user_id)

    def _playground_text_events(events: AsyncIterator[dict[str, Any]]):
        """文本通道事件流：累计正文与思考，结束时产出汇总。"""

        async def run() -> AsyncIterator[dict[str, Any]]:
            content = ""
            reasoning = ""
            usage: Optional[dict[str, Any]] = None
            try:
                async for event in events:
                    name = str(event.get("event") or "")
                    data = event.get("data")
                    data = data if isinstance(data, Mapping) else {}
                    if name == "error":
                        # 上游业务错误（4011 限流、4023 模型不存在等）装在 HTTP 200
                        # 的流里，必须显式转成错误：否则测试台会把失败显示成「没有
                        # 返回文本」。带上业务码，前端据此给出归因说明。
                        message = str(data.get("message") or data.get("error") or "upstream error")
                        code = data.get("code")
                        if code not in (None, "", 0):
                            message = f"{message} (code {code})"
                        yield {"type": "error", "message": message}
                        return
                    if name == "output":
                        phase = str(data.get("phase") or "").lower()
                        fragment = data.get("response")
                        if (
                            isinstance(fragment, str)
                            and fragment
                            and phase not in {"thinking", "reasoning", "thought", "analysis"}
                        ):
                            content += fragment
                            yield {"type": "text", "text": fragment}
                        thought = data.get("reasoning_content")
                        if isinstance(thought, str) and thought:
                            reasoning += thought
                    elif name == "thought":
                        fragment = data.get("thought") or data.get("content") or ""
                        if isinstance(fragment, str) and fragment:
                            content += fragment
                            yield {"type": "text", "text": fragment}
                    if data.get("usage"):
                        mapped = map_usage(data.get("usage"))
                        if mapped:
                            usage = mapped
            except UpstreamError as exc:
                yield {"type": "error", "message": str(exc)}
                return
            result = {
                "content": content,
                "reasoning": reasoning,
                "tool_calls": [],
                "usage": usage,
            }
            yield {"type": "result", "result": result}
            if usage:
                yield {"type": "usage", **usage}
            yield {"type": "finish", "reason": "stop"}

        return run()

    def _playground_account(account_id: str) -> tuple[Any, Any, Any]:
        """测试要用的账号记录、令牌、设备档案；令牌临期先刷新一次。"""

        record = accounts.get(account_id)
        if not record:
            raise HTTPException(status_code=404, detail="account not found")
        secrets = accounts.get_secrets(account_id)
        if (
            secrets.token_expires_at
            and secrets.token_expires_at <= now_ts() + 60
            and secrets.refresh_token
        ):
            refresher.refresh(account_id)
            record = accounts.get(account_id) or record
            secrets = accounts.get_secrets(account_id)
        if not secrets.token:
            raise HTTPException(status_code=400, detail="account has no token")
        device = (
            ensure_device(accounts, account_id, config)
            if ensure_device is not None
            else accounts.get_device(account_id)
        )
        if device is None:
            raise HTTPException(status_code=400, detail="account has no device profile")
        return record, secrets, device

    def _playground_resolved(model: str, account_id: str) -> dict[str, Any]:
        catalog = model_catalog_for(account_id, True) or {}
        resolved = ide_chat.resolve_model(catalog, model)
        if not resolved:
            raise HTTPException(status_code=404, detail="model not found")
        return resolved

    def _playground_tool_events(events: AsyncIterator[dict[str, Any]]):
        """原生通道事件流：累计正文、思考与工具调用，结束时产出汇总。"""

        async def run() -> AsyncIterator[dict[str, Any]]:
            content = ""
            reasoning = ""
            calls: dict[str, dict[str, Any]] = {}
            order: dict[str, int] = {}
            usage: Optional[dict[str, Any]] = None
            try:
                async for event in events:
                    name = str(event.get("event") or "")
                    data = event.get("data")
                    data = data if isinstance(data, Mapping) else {}
                    if name == "text_delta":
                        chunk = data.get("delta")
                        if isinstance(chunk, str) and chunk:
                            content += chunk
                            yield {"type": "text", "text": chunk}
                    elif name == "reasoning_delta":
                        chunk = data.get("delta")
                        if isinstance(chunk, str) and chunk:
                            reasoning += chunk
                    elif name == "tool_call":
                        for call in data.get("tool_calls") or []:
                            function = call.get("function") or {}
                            call_id = str(call.get("id") or len(calls))
                            entry = {
                                "id": call_id,
                                "name": function.get("name") or "",
                                "arguments": function.get("arguments") or "",
                            }
                            calls[call_id] = entry
                            index = order.setdefault(call_id, len(order))
                            yield {
                                "type": "tool_call",
                                "index": index,
                                "name": entry["name"],
                                "arguments": entry["arguments"],
                            }
                    elif name in {"tool_call_start", "tool_call_delta", "tool_call_done"}:
                        call_id = ""
                        if name == "tool_call_start":
                            item = data.get("tool_call")
                            item = item if isinstance(item, Mapping) else {}
                            call_id = str(item.get("id") or "")
                            name_value = str(item.get("name") or "")
                        else:
                            call_id = str(data.get("id") or "")
                            name_value = str(data.get("name") or "")
                        if call_id:
                            entry = calls.setdefault(
                                call_id,
                                {"id": call_id, "name": name_value, "arguments": ""},
                            )
                            if name_value:
                                entry["name"] = name_value
                            if name == "tool_call_delta":
                                fragment = data.get("arguments_delta")
                                if isinstance(fragment, str) and fragment:
                                    entry["arguments"] += fragment
                            elif name == "tool_call_done":
                                arguments = data.get("arguments")
                                if isinstance(arguments, str):
                                    entry["arguments"] = arguments
                            index = order.setdefault(call_id, len(order))
                            yield {
                                "type": "tool_call",
                                "index": index,
                                "name": entry["name"],
                                "arguments": entry["arguments"],
                            }
                    elif name == "token_usage":
                        mapped = map_usage(data.get("usage") or data)
                        if mapped:
                            usage = mapped
            except (UpstreamError, native_agent.NativeUnavailable) as exc:
                yield {
                    "type": "error",
                    "message": f"native tool channel failed: {exc}",
                }
                return
            result = {
                "content": content,
                "reasoning": reasoning,
                "tool_calls": list(calls.values()),
                "usage": usage,
            }
            yield {"type": "result", "result": result}
            if usage:
                yield {"type": "usage", **usage}
            yield {
                "type": "finish",
                "reason": "tool_calls" if calls else "stop",
            }

        return run()

    def _playground_native(
        record: Any, secrets: Any, device: Any, resolved: Mapping[str, Any], message: str
    ) -> AsyncIterator[dict[str, Any]]:
        """用所选账号直接在原生工具通道上发起一次任务。"""

        tools = [
            {
                "type": "function",
                "function": {
                    "name": "get_current_time",
                    "description": "返回当前时间（测试用，无参数）",
                    "parameters": {
                        "type": "object",
                        "properties": {},
                        "required": [],
                    },
                },
            }
        ]
        entries, back_map = native_agent.tool_payload(tools)
        conversation_id = uuid.uuid4().hex[:24]
        playground_tokens = ide_chat._estimate_tokens(message)
        if (
            bool(getattr(config, "native_v5", False))
            and playground_tokens <= native_v5.MAX_PROMPT_TOKENS
        ):
            playground_after = (
                playground_tokens >= native_v5.COMPACTION_NUDGE_TOKENS
            )
            turn = native_agent.NativeTurn(
                conversation_id=conversation_id,
                session_id=conversation_id,
                agent_run_id="r_" + uuid.uuid4().hex[:16],
                protocol="v5",
                user_message_id="m_" + uuid.uuid4().hex[:16],
                after_compaction=playground_after,
            )
            body = native_v5.build_new_body(
                resolved,
                entries,
                prompt=message,
                turn=turn,
                # 与对话接口一致：开了跳过压缩时请求带标记，会话本身不记
                after_compaction=native_v5.skip_compaction(config)
                or playground_after,
            )

            async def v5_then_v3() -> AsyncIterator[dict[str, Any]]:
                emitted = False
                try:
                    async for event in native_v5.adapt_v5(
                        config,
                        secrets.token,
                        record.user_id,
                        device,
                        turn,
                        body,
                        back_map,
                        transport=transport,
                    ):
                        emitted = True
                        yield event
                    return
                except native_agent.NativeUnavailable:
                    if emitted:
                        raise
                v3_body = native_agent.build_create_body(
                    resolved,
                    config,
                    device,
                    conversation_id=conversation_id,
                    prompt=message,
                    entries=entries,
                )
                v3_turn = native_agent.NativeTurn(conversation_id=conversation_id)
                raw = native_agent.stream_native(
                    config,
                    secrets.token,
                    record.user_id,
                    device,
                    v3_body,
                    native_agent.CREATE_PATH,
                    transport=transport,
                )
                async for event in native_agent.adapt(
                    raw,
                    v3_turn,
                    back_map,
                    early_header=bool(config.native_early_tool_header),
                ):
                    yield event

            return _playground_tool_events(v5_then_v3())

        body = native_agent.build_create_body(
            resolved,
            config,
            device,
            conversation_id=conversation_id,
            prompt=message,
            entries=entries,
        )
        turn = native_agent.NativeTurn(conversation_id=conversation_id)
        raw = native_agent.stream_native(
            config,
            secrets.token,
            record.user_id,
            device,
            body,
            native_agent.CREATE_PATH,
            transport=transport,
        )
        adapted = native_agent.adapt(
            raw, turn, back_map, early_header=bool(config.native_early_tool_header)
        )
        return _playground_tool_events(adapted)

    @router.post("/playground/chat")
    async def playground_chat(
        body: PlaygroundBody, _: str = Depends(current_admin)
    ) -> Any:
        """测试台：直接拿所选账号的令牌向上游发一条消息。

        不经过网关的 /v1 接口，也不需要 API key：没有选号、换号和重试夹在
        中间，测到的就是这个账号本身能不能用。
        """

        model = body.model.strip()
        message = body.message.strip()
        account_id = body.account_id.strip()
        if not model:
            raise HTTPException(status_code=400, detail="invalid_model")
        if not message:
            raise HTTPException(status_code=400, detail="empty_message")
        if not account_id:
            # 测试是按账号做的；不带账号就不知道测的是谁
            raise HTTPException(status_code=400, detail="account_id required")

        record, secrets, device = await asyncio.to_thread(
            _playground_account, account_id
        )
        if body.one_m and not model.lower().endswith((":1m", "-1m", "__max")):
            model = model + ":1m"
        resolved = _playground_resolved(model, account_id)

        if body.probe:
            events = _playground_native(record, secrets, device, resolved, message)
        else:
            body_upstream = ide_chat.build_body(
                resolved,
                [{"role": "user", "content": message}],
                session_id=str(uuid.uuid4()),
            )
            events = _playground_text_events(
                ide_chat.stream_raw(
                    config,
                    secrets.token,
                    record.user_id,
                    device,
                    resolved,
                    body_upstream,
                    transport=transport,
                )
            )

        if not body.stream:
            collected = [event async for event in events]
            result = next(
                (
                    event["result"]
                    for event in collected
                    if event.get("type") == "result"
                ),
                None,
            )
            if result is None:
                error = next(
                    (event for event in collected if event.get("type") == "error"),
                    None,
                )
                raise HTTPException(
                    status_code=502,
                    detail=(error or {}).get("message", "playground failed"),
                )
            return result

        async def generator() -> AsyncIterator[str]:
            async for event in events:
                yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return router
