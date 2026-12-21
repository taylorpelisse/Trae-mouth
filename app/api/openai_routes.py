from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any, AsyncIterator, Callable, Iterable, Mapping, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..accounts.router import AccountRouter
from ..upstream import (
    activity,
    ide_chat,
    ide_upload,
    model_catalog,
    native_agent,
    native_billing,
    native_v5,
    web_chat,
)
from ..upstream.ide_chat import (
    TextAccumulator,
    ToolBlockFilter,
    UpstreamError,
    map_usage,
)
from .. import features
from .. import fingerprint
from .. import media_gen
from .. import update as update_service
from ..image_history import ImageHistoryStore
from ..security import client_ip
from ..tool_result_store import READ_TOOL_RESULT_NAME, ToolResultStore
from . import anthropic_routes, responses_routes

logger = logging.getLogger(__name__)

LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

# 确定性原生失败（参数不兼容、路由不支持、4001）按 (账号, 模型) 记住，
# 短期直接走文本桥，省掉每个请求都先失败一次的代价。瞬时故障（5xx、
# 连接抖动、空轮）不记，避免一次偶然失败把账号长期降级。
NATIVE_UNSUPPORTED: dict[tuple[str, str], float] = {}
NATIVE_UNSUPPORTED_TTL = 600

# 上游 4031（不带 message）表示这个账号已经没有这个模型：日额度耗尽或权益
# 被摘除。按 (账号, 模型) 记到次日 0 点，选号时直接跳过，避免每个请求都先在
# 坏号上失败一次再换号（实测 4 个号被摘除后，minimax-m4 的每轮请求都在
# 它们身上白烧两次重试）。额度按自然日重置，过点自动再试一次，不用重启。
MODEL_DETACHED: dict[tuple[str, str], float] = {}
# 4031 只是「这个号没有这个模型」，换号就能解决。单次请求里最多少试这么多
# 个号，不要因为连续报同一个错误就提前收手。
MODEL_DETACHED_ACCOUNT_TRIES = 10


def _next_midnight(now: float | None = None) -> float:
    """下一个本地 0 点的时间戳。跨月、跨年由 mktime 自己进位。"""

    local = time.localtime(time.time() if now is None else now)
    return time.mktime(
        (local.tm_year, local.tm_mon, local.tm_mday + 1, 0, 0, 0, 0, 0, -1)
    )


def model_detached(account_id: str, model: str) -> bool:
    """这个账号与模型最近是否被上游摘掉（4031）。"""

    key = (str(account_id or ""), str(model or ""))
    until = MODEL_DETACHED.get(key)
    if until is None:
        return False
    if until <= time.time():
        MODEL_DETACHED.pop(key, None)
        return False
    return True


def note_model_detached(account_id: str, model: str) -> None:
    key = (str(account_id or ""), str(model or ""))
    until = _next_midnight()
    if key not in MODEL_DETACHED:
        logger.warning(
            "model %s detached for account %s; skip until next midnight (%ds)",
            model,
            account_id,
            max(0, int(until - time.time())),
        )
    MODEL_DETACHED[key] = until


def detached_models_for(account_id: str) -> list[str]:
    """这个账号当前被摘除的模型，供后台账号列表标记。"""

    now = time.time()
    found: list[str] = []
    for (account, model), until in list(MODEL_DETACHED.items()):
        if account != str(account_id or ""):
            continue
        if until <= now:
            MODEL_DETACHED.pop((account, model), None)
            continue
        found.append(model)
    return sorted(set(found))


# 带工具却只出思考、没有任何正文或调用：模型把输出额度耗在思考里。除了报错，
# 同一请求里自动重建一轮把答案追回来，客户端不必手动重发（实测重试即可恢复）。
_REASONING_ONLY_ERROR = "model returned reasoning but no tool call"
# 调用写到一半被输出额度截断、参数写坏、还原不出声明过的工具：同请求重建一轮
# 让模型重写，比直接把 length/502 丢给客户端更接近「任务继续」。
_NATIVE_REWRITE_ERRORS = frozenset(
    {
        _REASONING_ONLY_ERROR,
        "tool call output was truncated before completion",
        "model returned a tool call with invalid arguments",
        "model returned an unrecognized tool call",
    }
)
# 只出思考没发调用时最多重建两轮：一次重建仍失败的概率不低（实测约一半）。
_NATIVE_REWRITE_ATTEMPTS = 2


class EmptyUpstreamError(UpstreamError):
    """Upstream finished without producing any payload."""


@dataclass(frozen=True)
class ApiAuth:
    key_id: str = ""
    name: str = ""
    scopes: tuple[str, ...] = ("chat", "models")
    # Key 级账号绑定：空表示全部账号；非空时只在这些账号里挑号
    allowed_accounts: tuple[str, ...] = ()
    # 服务账号池：非空时只在这个池的账号里挑号，优先于 allowed_accounts
    pool_id: str = ""
    static: bool = True

    def allows(self, scope: str) -> bool:
        return self.static or scope in self.scopes


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    model: str
    messages: list[dict[str, Any]] = Field(min_length=1)
    stream: bool = False
    tools: Optional[list[Any]] = None
    tool_choice: Any = None
    parallel_tool_calls: Optional[bool] = None
    reasoning_effort: Optional[str] = None
    max_tokens: Optional[int] = None
    max_completion_tokens: Optional[int] = None
    trae_max_mode: Optional[bool] = None
    max_mode: Optional[bool] = None


class ImageGenerationRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    model: str = "seedream-5"
    prompt: str = ""
    size: str = "1024x1024"
    n: int = 1
    response_format: str = "url"
    watermark: bool = False
    image: Optional[str] = None
    reference_images: list[str] = Field(default_factory=list)


class VideoGenerationRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    model: str = "doubao-seedance-2-0-mini"
    prompt: str = ""
    resolution: str = "720p"
    ratio: str = "adaptive"
    duration: int = 5
    watermark: bool = False
    reference_images: list[str] = Field(default_factory=list)
    reference_video: Optional[str] = None


def _sse(payload: Mapping[str, Any]) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def _tool_call_id(index: int, name: str, arguments: Any, namespace: str = "") -> str:
    raw = (
        f"{namespace}:{index}:{name}:"
        + json.dumps(arguments, sort_keys=True, ensure_ascii=False)
    )
    return "call_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]


def _normalize_finish_reason(reason: str) -> str:
    reason = str(reason or "").strip().lower()
    if reason in {"max_tokens", "max_output_tokens", "model_output_truncated"}:
        return "length"
    if reason in {"stop", "length", "content_filter", "tool_calls"}:
        return reason
    return "stop"


def _int_limit(value: Any) -> int:
    """客户端声明的输出上限；非法值当作未声明，不让整个请求 500。"""

    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


_REASONING_RANKS = {
    "minimal": 0,
    "low": 0,
    "light": 0,
    "lite": 0,
    "medium": 1,
    "high": 2,
    "xhigh": 3,
    "extra_high": 3,
    "max": 4,
    "ultra": 4,
}


def _nearest_reasoning_level(
    requested: str, levels: list[str], default: str = ""
) -> str:
    """Map a client effort onto the model's supported levels.

    Workbuddy-style auto-downgrade is preferable to a hard 400 when a client
    asks for ``light`` on a high-only model, or ``extra_high`` on a model that
    tops out at ``high``.
    """

    requested = str(requested or "").strip()
    levels = [str(level) for level in levels if str(level).strip()]
    if not levels:
        return requested
    if requested in levels:
        return requested
    if not requested:
        return default if default in levels else levels[0]
    target = _REASONING_RANKS.get(requested.lower(), 1)
    ranked = [
        (_REASONING_RANKS.get(level.lower(), 1), index, level)
        for index, level in enumerate(levels)
    ]
    lower = [item for item in ranked if item[0] <= target]
    if lower:
        return max(lower, key=lambda item: (item[0], item[1]))[2]
    return min(ranked, key=lambda item: (item[0], item[1]))[2]


def _should_failover_status(status_code: int) -> bool:
    return status_code in {0, 401, 403, 429} or status_code >= 500


# 换号后原生任务留在原账号上，这一轮只能整段重放。一次请求里重放一次就够：
# 再换号再重放等于每换一次把全量上下文重发一遍（实测 5 秒内三次 50 万字符），
# 而且上游往往给出同一个错误。
MAX_SWITCH_REPLAYS = 1

# V5 失败后先留在 V5 重试的等待时间（秒），用尽后才退回 v3
V5_BUSY_RETRY_DELAYS = (1.0, 2.0, 4.0)
V5_TRANSIENT_RETRY_DELAYS = (0.5, 1.5)


def _state_owner_accounts(
    native_store: Any,
    conversation_key: str,
    ttl: int = 0,
) -> set[str]:
    """这条会话的原生任务留在哪些账号上。"""

    owners: set[str] = set()
    try:
        for item in native_store.list(conversation_key):
            account_id = str(getattr(item, "account_id", "") or "")
            # 过期的状态本来就续不上、必然整段重放，不算归属，
            # 否则它会把一次正常的重放误判成「又要重放」。
            if account_id and native_agent.state_is_fresh(item, ttl):
                owners.add(account_id)
    except Exception:  # noqa: BLE001
        logger.debug("failed to list conversation state", exc_info=True)
    return owners


def _switch_replay_blocked(
    owners: set[str], account_id: str, switch_replays: int
) -> bool:
    """这一轮又要整段重放，而本次请求已经重放过一次。"""

    return (
        bool(owners)
        and account_id not in owners
        and switch_replays >= MAX_SWITCH_REPLAYS
    )


def _assistant_message_signature(message: Mapping[str, Any]) -> tuple[str, tuple]:
    """提取 assistant 消息的可比较签名（文本 + 工具调用 id/name）。"""

    content = message.get("content")
    parts: list[str] = []
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, (list, tuple)):
        for part in content:
            if isinstance(part, Mapping):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
    text = "".join(parts).strip()
    calls: list[tuple[str, str]] = []
    raw_calls = message.get("tool_calls")
    if isinstance(raw_calls, list):
        for call in raw_calls:
            if not isinstance(call, Mapping):
                continue
            function = call.get("function")
            function = function if isinstance(function, Mapping) else {}
            calls.append(
                (
                    str(call.get("id") or ""),
                    str(function.get("name") or call.get("name") or ""),
                )
            )
    return text, tuple(calls)


def _v5_last_assistant_signature(session: Any) -> Optional[tuple[str, tuple]]:
    """服务端历史里最后一条助手消息的签名（文本 + 工具调用 id/name）。"""

    actual: Optional[tuple[str, tuple]] = None
    for history in getattr(session, "histories", None) or []:
        if not isinstance(history, Mapping):
            continue
        raw = history.get("messages")
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            continue
        if not isinstance(parsed, Mapping):
            continue
        raw_messages = parsed.get("raw_messages")
        if not isinstance(raw_messages, list):
            continue
        for item in raw_messages:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("role") or "").lower() != "assistant":
                continue
            text_parts: list[str] = []
            content = item.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, Mapping):
                        text = part.get("text")
                        if isinstance(text, str):
                            text_parts.append(text)
            elif isinstance(content, str):
                text_parts.append(content)
            calls: list[tuple[str, str]] = []
            for call in item.get("tool_calls") or []:
                if not isinstance(call, Mapping):
                    continue
                function_call = call.get("function_call")
                if not isinstance(function_call, Mapping):
                    function_call = call.get("function")
                if not isinstance(function_call, Mapping):
                    function_call = {}
                calls.append(
                    (
                        str(call.get("id") or ""),
                        str(
                            function_call.get("name")
                            or call.get("name")
                            or ""
                        ),
                    )
                )
            actual = ("".join(text_parts).strip(), tuple(calls))
    # 文本或工具调用至少一项非空；两者都为空视为没有可用的签名。
    if actual is not None and not actual[0] and not actual[1]:
        return None
    return actual


def _v5_history_matches_payload(
    session: Any, messages: Iterable[Mapping[str, Any]]
) -> bool:
    """只有服务端历史与本轮请求的上一轮 assistant 对得上才复用 V5 上下文。"""

    if session is None or session.pending:
        return False
    expected: Optional[tuple[str, tuple]] = None
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        if str(message.get("role") or "").lower() == "assistant":
            expected = _assistant_message_signature(message)
    if expected is None:
        return False
    actual = _v5_last_assistant_signature(session)
    return actual is not None and actual == expected


def _v5_first_user_text(history: Mapping[str, Any]) -> str:
    """一条服务端历史（user_input）里最早出现的用户文字。"""

    raw = history.get("messages")
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return ""
    if not isinstance(parsed, Mapping):
        return ""
    for item in parsed.get("raw_messages") or []:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("role") or "").lower() != "user":
            continue
        content = item.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, Mapping)
            )
        return ""
    return ""


def _v5_carry_plan(
    sources: Iterable[Any], messages: Iterable[Mapping[str, Any]]
) -> Optional[tuple[Any, list[Any]]]:
    """为新建的 V5 上下文找一段可以带过去的历史。

    返回（来源会话，这次请求里位于来源最后一轮之后的消息）。来源会话的最后一轮
    必须能在请求的消息里对上：还有未回灌的调用时按调用 id 对，否则按助手消息的
    签名对；开头那条用户消息也要对得上。对不上说明客户端的历史已经和上游留存
    的不是同一段，不能带，返回 None。
    """

    items = [message for message in messages if isinstance(message, Mapping)]
    opening = next(
        (
            _message_fingerprint_text(message)
            for message in items
            if str(message.get("role") or "").lower() == "user"
        ),
        "",
    ).strip()
    for source in sources:
        histories = list(getattr(source, "histories", None) or [])
        history_ids = list(getattr(source, "history_ids", None) or [])
        if not histories or not history_ids:
            continue
        pending_ids = {
            str(item.get("id") or "")
            for item in (getattr(source, "pending", None) or [])
            if isinstance(item, Mapping)
        }
        signature = None if pending_ids else _v5_last_assistant_signature(source)
        if not pending_ids and signature is None:
            continue
        if opening:
            first_entry = next(
                (
                    history
                    for history in histories
                    if isinstance(history, Mapping)
                    and str(history.get("source") or "") == "user_input"
                ),
                None,
            )
            if first_entry is None or opening[:120] not in _v5_first_user_text(first_entry):
                continue
        index = -1
        for position, message in enumerate(items):
            if str(message.get("role") or "").lower() != "assistant":
                continue
            if pending_ids:
                call_ids = {
                    str(call.get("id") or "")
                    for call in message.get("tool_calls") or []
                    if isinstance(call, Mapping)
                }
                if call_ids & pending_ids:
                    index = position
            elif _assistant_message_signature(message) == signature:
                index = position
        if index < 0:
            continue
        return source, items[index + 1:]
    return None


# 上游表示「这个账号没有额度了」的业务码。4008 实测对应
# 「Your requests have exceeded the quota」；1008 由管理员确认同为积分不足。
CREDITS_EXHAUSTED_CODES = ("4008", "1008")
_CREDITS_EXHAUSTED_CODE = re.compile(r"code\s*[=:]\s*(?:4008|1008)(?!\d)|\(code\s*(?:4008|1008)\)")


def _credits_exhausted(exc: BaseException) -> bool:
    """上游是否明确表示这个账号已经没额度了。

    命中时把本地有效余额直接压到 0，选号立刻跳过它；等下次积分校准
    再从上游拿真实余额，不必等到定时刷新才发现。

    先看上游业务码（4008 / 1008），再看报错文字：上游换文案时业务码不变。
    """

    if str(getattr(exc, "code", "") or "").strip() in CREDITS_EXHAUSTED_CODES:
        return True
    text = str(exc).lower()
    if _CREDITS_EXHAUSTED_CODE.search(text):
        return True
    return any(
        part in text
        for part in (
            "exceeded the quota",
            "quota exceeded",
            "insufficient credit",
            "no credit",
            "积分不足",
            "额度不足",
        )
    )


def _as_uuid(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return str(uuid.UUID(text))
    except ValueError:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, "trae-mouth-explicit:" + text))


def _scoped_session_key(value: str, namespace: str = "") -> str:
    """Map an explicit session id into the API-key namespace.

    Explicit ids come from clients and may collide across tenants; all native
    state and session-control lookups must use this scoped key.
    """

    external = _as_uuid(value)
    if not external:
        return ""
    material = "\x1f".join(
        (
            "trae-mouth-explicit-conversation-v1",
            str(namespace or ""),
            external,
        )
    )
    return str(uuid.uuid5(uuid.NAMESPACE_URL, material))


def _explicit_session_key(value: str, namespace: str = "") -> tuple[str, str]:
    external = _as_uuid(value)
    if not external:
        return "", ""
    return _scoped_session_key(external, namespace), external


def _message_fingerprint_text(message: Mapping[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, Mapping):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif part.get("type") in {"image_url", "image"}:
                    parts.append(json.dumps(part, sort_keys=True, ensure_ascii=False))
        return "".join(parts)
    if isinstance(content, Mapping):
        return json.dumps(content, sort_keys=True, ensure_ascii=False)
    return "" if content is None else str(content)


def _conversation_key(
    payload: ChatRequest, request: Request, namespace: str = ""
) -> tuple[str, bool, str]:
    """Return a stable per-conversation key and whether the client supplied it.

    OpenAI Chat Completions has no standard conversation id, so clients that
    resend the full history are identified by their first user message.  This
    keeps the upstream conversation/session id stable across tool-result turns,
    which is required for the model to consume the previous tool call instead
    of issuing it again.
    """

    extras = getattr(payload, "model_extra", None) or {}
    metadata = extras.get("metadata")
    header_values = (
        request.headers.get("x-conversation-id"),
        request.headers.get("x-session-id"),
        request.headers.get("x-trae-session-id"),
        request.headers.get("x-prompt-cache-key"),
    )
    body_values = (
        extras.get("conversation_id"),
        extras.get("conversationId"),
        extras.get("session_id"),
        extras.get("sessionId"),
        extras.get("prompt_cache_key"),
        extras.get("promptCacheKey"),
    )
    metadata_values = ()
    if isinstance(metadata, Mapping):
        metadata_values = (
            metadata.get("conversation_id"),
            metadata.get("session_id"),
            metadata.get("prompt_cache_key"),
        )
    for value in header_values + body_values + metadata_values:
        if isinstance(value, str) and value.strip():
            scoped, external = _explicit_session_key(value, namespace)
            if scoped:
                # 客户端显式指定的会话 id 原样回显（客户端据此做粘性）；
                # 存储键按 API Key 命名空间隔离，避免跨租户访问会话状态。
                return scoped, True, external

    first_user = ""
    system_text = ""
    for message in payload.messages:
        if not isinstance(message, Mapping):
            continue
        role = str(message.get("role") or "").lower()
        text = _message_fingerprint_text(message)
        if role == "system" and not system_text:
            system_text = text
        elif role == "user" and not first_user:
            first_user = text
    user_key = str(extras.get("user") or extras.get("safety_identifier") or "")
    model_key = str(payload.model or "").strip().lower()
    for suffix in (":1m", "-1m", "__max"):
        if model_key.endswith(suffix):
            model_key = model_key[: -len(suffix)]
            break
    material = "\x1f".join(
        (
            "trae-mouth-conversation-v1",
            # 不同 Key 各自成会话：否则相同模型 + 相同首条消息会共用账号粘性
            # 与原生会话（含 task_id），两个租户会串到彼此的任务上。
            str(namespace or ""),
            model_key,
            user_key,
            first_user,
            "" if first_user else system_text,
        )
    )
    return str(uuid.uuid5(uuid.NAMESPACE_URL, material)), False, ""


def _model_key(model: Any) -> str:
    """模型在会话记录里的记法：小写，去掉上下档位的后缀。"""

    model_key = str(model or "").strip().lower()
    for suffix in (":1m", "-1m", "__max"):
        if model_key.endswith(suffix):
            return model_key[: -len(suffix)]
    return model_key


def _conversation_family(
    payload: ChatRequest, request: Request, namespace: str = ""
) -> str:
    """同一段对话的族号，与模型无关：切换模型后会话键会变，族号不变。

    客户端显式给了会话号时，会话号本身跨模型不变，直接用它；否则按
    「Key + 首条用户消息」派生，和会话键的差别只是不含模型。
    """

    extras = getattr(payload, "model_extra", None) or {}
    metadata = extras.get("metadata")
    values = (
        request.headers.get("x-conversation-id"),
        request.headers.get("x-session-id"),
        request.headers.get("x-trae-session-id"),
        request.headers.get("x-prompt-cache-key"),
        extras.get("conversation_id"),
        extras.get("conversationId"),
        extras.get("session_id"),
        extras.get("sessionId"),
        extras.get("prompt_cache_key"),
        extras.get("promptCacheKey"),
    )
    if isinstance(metadata, Mapping):
        values += (
            metadata.get("conversation_id"),
            metadata.get("session_id"),
            metadata.get("prompt_cache_key"),
        )
    for value in values:
        if isinstance(value, str) and value.strip():
            scoped, _external = _explicit_session_key(value, namespace)
            if scoped:
                return "explicit:" + scoped
    first_user = ""
    system_text = ""
    for message in payload.messages:
        if not isinstance(message, Mapping):
            continue
        role = str(message.get("role") or "").lower()
        text = _message_fingerprint_text(message)
        if role == "system" and not system_text:
            system_text = text
        elif role == "user" and not first_user:
            first_user = text
    user_key = str(extras.get("user") or extras.get("safety_identifier") or "")
    material = "\x1f".join(
        (
            "trae-mouth-conversation-family-v1",
            str(namespace or ""),
            user_key,
            first_user,
            "" if first_user else system_text,
        )
    )
    return str(uuid.uuid5(uuid.NAMESPACE_URL, material))


def _image_scope(
    conversation_key: str, explicit: bool, client_ip: str
) -> str:
    """历史图片的作用域。

    隐式会话（客户端没给会话 id）只按「模型 + 首条消息 + Key」派生，
    同一个 Key 下的两个用户用相同首句会撞到一起。这里再带上客户端 IP
    做隔离：不同来源看不到彼此的历史图片；显式会话 id 已经能区分租户，
    不再掺 IP，避免 IP 变化导致图片引用突然丢失。
    """

    if explicit or not client_ip:
        return conversation_key
    material = "trae-mouth-image-v1\x1f" + conversation_key + "\x1f" + client_ip
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _requested_account_id(payload: ChatRequest, request: Request) -> str:
    extras = getattr(payload, "model_extra", None) or {}
    for value in (
        request.headers.get("x-account-id"),
        request.headers.get("x-trae-account-id"),
        extras.get("account_id"),
        extras.get("accountId"),
    ):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _system_fingerprint(model: str) -> str:
    """稳定的后端指纹：同一模型固定，客户端据此判断后端有没有换。"""

    material = "trae-mouth:" + str(model or "").strip().lower()
    return hashlib.sha1(material.encode("utf-8")).hexdigest()[:16]


# 原生历史预算：先取模型的真实输入上限，再按这条会话实测的「渲染字符 /
# prompt_tokens」换算成字符。正常由客户端先压缩，网关只在真的碰到硬上限
# 时才兜底裁一次。
#
# 目录里 model_detail_list 的 prompt_max_tokens 已经是 max_context 扣掉输出
# 预留后的输入上限（例如 1000000 − 64000 = 936000），按它的 98% 算；拿
# max_context 乘 99.5% 会算到上限之外，整段重放时上游直接返回空响应。
_PROMPT_MAX_SHARE = 0.98
_HISTORY_CONTEXT_SHARE = 0.995
_HISTORY_RATIO_DEFAULT = 1.6
_HISTORY_RATIO_MIN = 1.2
_HISTORY_RATIO_MAX = 4.0
# 还没实测过时，非中文内容按最多 3.0 字符/token 估：代码、JSON 类内容的
# 实测值就在 3.0 左右，按 4.3 估会把已超限的请求当成没到顶。
_HISTORY_RATIO_FALLBACK = 3.0
_HISTORY_CHARS_CEILING = 4_000_000
_HISTORY_DEFAULT_CONTEXT = 1_000_000
# conversation_key -> (ratio, 更新时间)；只放内存，重启后回落到保守值
_HISTORY_RATIOS: dict[str, tuple[float, float]] = {}
# request_id -> (渲染字符数, 计划模式)，用于回填上面的比例。
# 按请求记而不是按会话记：并发分支共用一个 conversation_key 时，按会话
# 存会把 A 的字符数和 B 的用量配对，算出的比例会被压到下限。
_LAST_RENDER: dict[str, tuple[int, str]] = {}


def _history_ratio(conversation_key: str) -> tuple[float, str]:
    entry = _HISTORY_RATIOS.get(conversation_key)
    if entry is not None:
        ratio, updated = entry
        if time.time() - updated <= 6 * 3600:
            return ratio, "measured"
    return _HISTORY_RATIO_DEFAULT, "default"


def remember_history_ratio(
    conversation_key: str, prompt_chars: int, prompt_tokens: int
) -> None:
    """用一轮整段重放的实测数据更新字符/token 比例。"""

    if not conversation_key or prompt_chars <= 0 or prompt_tokens <= 0:
        return
    ratio = prompt_chars / prompt_tokens
    ratio = min(_HISTORY_RATIO_MAX, max(_HISTORY_RATIO_MIN, ratio))
    _HISTORY_RATIOS[conversation_key] = (ratio, time.time())


def _native_trim_budget(
    prompt: str, token_budget: int, configured: int, measured_ratio: float = 0.0
) -> tuple[int, bool]:
    """返回（字符预算，是否需裁）。

    token_budget 是模型输入上限乘通道占比，换算成字符要用真实的字符/token。
    measured_ratio 是同一会话上一轮实测的「渲染字符 / 上游 prompt_tokens」；
    没有实测时按内容估算，但非中文内容封顶 3.2 字符/token——代码和 JSON 的
    实测值在 3.0 左右，按 4.3 估会把已经超限的请求当成没到顶，原样发上游后
    只拿到空响应。
    """

    if token_budget <= 0 and configured <= 0:
        return len(prompt), False
    chars = len(prompt)
    budget = chars
    if token_budget > 0:
        if measured_ratio > 0:
            chars_per_token = measured_ratio
        else:
            estimated = ide_chat._estimate_tokens(prompt)
            chars_per_token = chars / estimated if estimated else 4.0
            chars_per_token = min(chars_per_token, _HISTORY_RATIO_FALLBACK)
        budget = min(budget, int(token_budget * chars_per_token))
    if configured > 0:
        budget = min(budget, configured)
    # 没超预算时返回原文长度，日志里的 limit 才不会固定成 4096
    if budget >= chars:
        return chars, False
    return max(4096, budget), True


def _merge_char_budget(configured: int, computed: int) -> int:
    """手动字符硬顶与自动字符预算取更小的那个。"""

    if configured > 0 and computed > 0:
        return min(configured, computed)
    return configured or computed


def _native_tools_for_request(
    tools: Any, tool_choice: Any, use_v5: bool, has_images: bool
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """构造原生通道的工具清单与回映射。

    带图片的会话额外注入网关自己的 view_image：历史图片在正文里只留引用，
    模型需要时调用它把图片内容回灌给上游。V5 只把 back_map 里登记过的名字
    当已声明工具，漏登记会把调用判成未声明工具，网关回「不可用」而不是
    代答回灌历史图片。
    """

    entries, back_map = native_agent.tool_payload(tools, tool_choice)
    if has_images:
        entries = entries + [native_agent.view_image_entry()]
        back_map = dict(back_map)
        back_map[
            native_agent.MCP_TOOL_PREFIX + native_agent.VIEW_IMAGE_NAME
        ] = native_agent.VIEW_IMAGE_NAME
    if not use_v5:
        # V3 续接只保留单条工具结果前约 1.7 万字节；网关内部工具让模型
        # 能按偏移读回被截断的完整结果，不暴露给下游客户端。
        entries = entries + [native_agent.read_tool_result_entry()]
        back_map = dict(back_map)
        back_map[
            native_agent.MCP_TOOL_PREFIX + native_agent.READ_TOOL_RESULT_NAME
        ] = native_agent.READ_TOOL_RESULT_NAME
    return entries, back_map


def _input_token_limit(entry: Mapping[str, Any]) -> tuple[int, float]:
    """返回（输入上限 token、折算比例）。

    目录给了 prompt_max_tokens 就用它 ×98%；没给才退回 max_context ×99.5%。
    前者已经是扣掉输出预留的真实输入上限，后者是上限本身，必须留更多余量。
    """

    prompt_max = int(entry.get("prompt_max_tokens") or 0)
    if prompt_max > 0:
        return prompt_max, _PROMPT_MAX_SHARE
    context = int(entry.get("max_context") or entry.get("context_window") or 0)
    if context <= 0:
        context = _HISTORY_DEFAULT_CONTEXT
    return context, _HISTORY_CONTEXT_SHARE


def _prompt_token_limit(resolved: Any) -> int:
    """模型的真实输入上限：优先 prompt_max_tokens，否则 max_context 减输出预留。"""

    entry: Mapping[str, Any] = {}
    if isinstance(resolved, Mapping):
        candidate = resolved.get("entry")
        if isinstance(candidate, Mapping):
            entry = candidate
    prompt_max = int(entry.get("prompt_max_tokens") or 0)
    if prompt_max > 0:
        return prompt_max
    context = int(entry.get("max_context") or entry.get("context_window") or 0)
    if context <= 0:
        context = _HISTORY_DEFAULT_CONTEXT
    output = int(entry.get("max_output") or 0)
    if 0 < output < context:
        return context - output
    return context


def _history_token_budget(resolved: Any) -> tuple[int, float]:
    """从解析结果取（输入 token 上限、折算比例）。"""

    entry: Mapping[str, Any] = {}
    if isinstance(resolved, Mapping):
        candidate = resolved.get("entry")
        if isinstance(candidate, Mapping):
            entry = candidate
    return _input_token_limit(entry)


def _history_char_budget(
    config: Any, conversation_key: str, resolved: Any
) -> tuple[int, float, str, int]:
    """返回（字符预算、换算比例、比例来源、模型输入上限）。"""

    context, share = _history_token_budget(resolved)
    ratio, source = _history_ratio(conversation_key)
    budget = int(context * share * ratio)
    # 显式设置的环境变量当硬顶；默认 0 表示按上面的动态预算
    configured = int(getattr(config, "native_history_chars", 0) or 0)
    if configured > 0:
        budget = min(budget, configured)
    budget = max(4096, min(budget, _HISTORY_CHARS_CEILING))
    return budget, ratio, source, context


def _request_input_floor(payload: ChatRequest) -> int:
    """这次请求自身的规模估算，用作返回给客户端的输入 token 下限。

    按全部消息（含工具调用参数）、系统提示和工具定义估算。估算器本身略偏高，
    符合「返回客户端可以偏大，但不能偏小」的要求。
    """

    total = 0
    for message in payload.messages:
        if not isinstance(message, Mapping):
            continue
        total += ide_chat._history_message_tokens(message)
        for call in message.get("tool_calls") or []:
            function = call.get("function") if isinstance(call, Mapping) else None
            if isinstance(function, Mapping):
                total += ide_chat._estimate_tokens(str(function.get("arguments") or "")) + 8
    for tool in payload.tools or []:
        if not isinstance(tool, Mapping):
            continue
        function = tool.get("function")
        source = function if isinstance(function, Mapping) else tool
        total += ide_chat._estimate_tokens(json.dumps(source, ensure_ascii=False))
    return total


class OpenAIStreamTranslator:
    def __init__(
        self,
        model: str,
        *,
        tools_expected: bool = False,
        reasoning_as_content: bool = True,
        tool_schemas: Optional[Mapping[str, Mapping[str, Any]]] = None,
        strict_tool_args: bool = True,
        tools_required: bool = False,
        max_tokens: int = 0,
        stream_tool_args: bool = True,
        input_floor: int = 0,
    ) -> None:
        self.model = model
        self.id = "chatcmpl-" + uuid.uuid4().hex
        self.created = int(time.time())
        self.reasoning = TextAccumulator()
        self.response = TextAccumulator()
        self.filter = ToolBlockFilter(allow_tool_calls=tools_expected)
        self.visible = ""
        # 实际下发（可能被 max_tokens 截断）的正文，非流式响应直接用它
        self.emitted_text = ""
        self.calls: list[dict[str, Any]] = []
        self._call_keys: set[str] = set()
        self._signature_ids: dict[str, set[str]] = {}
        self._native_call_ids: set[str] = set()
        self._emitted_call_indexes: set[int] = set()
        # 原生通道提前下发的调用头：id → 协议里的 index，以及已发过头的 id
        self._call_index: dict[str, int] = {}
        self._next_call_index = 0
        self._opened_calls: set[str] = set()
        # V5 增量参数：call_id → 当前已流式下发的名称/参数
        self._stream_calls: dict[str, dict[str, Any]] = {}
        self.usage: Optional[dict[str, Any]] = None
        # 返回给客户端的输入 token 不低于这个数（这次请求自身的规模估算）
        self.input_floor = max(0, int(input_floor or 0))
        self.finish_reason = "stop"
        self.started = False
        self.emitted_content = False
        self.emitted_reasoning = False
        self.saw_done = False
        self.queue_continue = False
        # 本轮是否出现过排队通知：排队导致的超时属于上游繁忙，不算账号故障。
        self.queue_seen = False
        self.content_filtered = False
        self.tools_expected = tools_expected
        self.dropped_truncated_call = False
        self.invalid_tool_arguments = False
        self.bare_call_attempt = False
        self.recovered_calls = 0
        self.recovered_from_reasoning = False
        self.reasoning_as_content = reasoning_as_content
        self.tool_schemas = dict(tool_schemas or {})
        self.strict_tool_args = strict_tool_args
        self.tools_required = tools_required
        # V5：大字符串参数边收边下发（可配置关闭）
        self.stream_tool_args = bool(stream_tool_args)
        # 下游声明的输出上限。上游不读这个参数，只能在网关侧按下发内容截断，
        # 并把收尾标成 length，客户端才知道自己拿到的是截断结果。
        self.max_tokens = max(0, int(max_tokens or 0))
        self._content_tokens = 0.0
        self.truncated = False

    @property
    def opened_calls(self) -> bool:
        """是否已经把调用头提前下发给客户端（下过就不能再整轮重试）。"""

        return bool(self._opened_calls)

    def _clip(self, delta: str) -> str:
        """按剩余输出额度裁剪文本增量；返回空串表示已用尽。"""

        if self.max_tokens <= 0:
            return delta
        room = self.max_tokens - self._content_tokens
        if room <= 0:
            if delta:
                self.truncated = True
            return ""
        cost = 0.0
        for char in delta:
            cost += 1.0 if anthropic_routes.is_wide_char(char) else 0.25
        if cost <= room:
            self._content_tokens += cost
            return delta
        out: list[str] = []
        used = 0.0
        for char in delta:
            step = 1.0 if anthropic_routes.is_wide_char(char) else 0.25
            if used + step > room:
                break
            out.append(char)
            used += step
        self._content_tokens += used
        self.truncated = True
        return "".join(out)

    def _chunk(
        self,
        delta: Mapping[str, Any],
        *,
        finish_reason: Optional[str] = None,
        usage: Optional[dict[str, Any]] = None,
    ) -> str:
        payload: dict[str, Any] = {
            "id": self.id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "system_fingerprint": _system_fingerprint(self.model),
            "choices": [
                {
                    "index": 0,
                    "delta": dict(delta),
                    "finish_reason": finish_reason,
                    "logprobs": None,
                }
            ],
        }
        if usage is not None:
            payload["usage"] = usage
        return _sse(payload)

    def _start(self, chunks: list[str]) -> None:
        if not self.started:
            self.started = True
            chunks.append(self._chunk({"role": "assistant"}))

    def _assign_index(self, call_id: str) -> int:
        """给调用分配稳定的协议 index；同一个 id 永远拿到同一个位置。"""

        index = self._call_index.get(call_id)
        if index is None:
            index = self._next_call_index
            self._next_call_index += 1
            if call_id:
                self._call_index[call_id] = index
        return index

    @staticmethod
    def _json_string_fragment(text: str) -> str:
        """把一段文本转成 JSON 字符串内容（不含两侧引号）。"""

        return json.dumps(text, ensure_ascii=False)[1:-1]

    def _ensure_stream_record(
        self, call_id: str, name: str, chunks: list[str]
    ) -> Optional[dict[str, Any]]:
        if not call_id:
            return None
        record = self._stream_calls.get(call_id)
        if record is None:
            if not name:
                return None
            if self.tool_schemas:
                if name not in self.tool_schemas:
                    return None
            elif not self.tools_expected:
                return None
            record = {
                "name": name,
                "args": "",
                "index": self._assign_index(call_id),
            }
            self._stream_calls[call_id] = record
        if call_id not in self._opened_calls:
            self._open_call(
                {"tool_call": {"id": call_id, "name": record["name"]}}, chunks
            )
            if call_id not in self._opened_calls:
                return None
        return record

    def _stream_call_delta(
        self, data: Mapping[str, Any], chunks: list[str]
    ) -> None:
        """V5 原生通道：调用头提前下发，参数增量先攒着，收齐后统一下发。

        参数由 tool_call_params 事件按结构化快照增量下发（见
        _stream_call_params）；这里的写入器片段只作收齐前的兜底，不再发给客户端。
        """

        call_id = str(data.get("id") or data.get("call_id") or "")
        name = str(data.get("name") or "")
        delta = data.get("arguments_delta")
        if not call_id:
            return
        record = self._ensure_stream_record(call_id, name, chunks)
        if record is None:
            return
        if isinstance(delta, str) and delta:
            record["args"] += delta

    def _streamable_field(self, name: str, key: str) -> bool:
        """这个字段能否边收边下发：schema 里必须是普通字符串。"""

        schema = self.tool_schemas.get(name)
        if not isinstance(schema, Mapping):
            return False
        props = schema.get("properties")
        if not isinstance(props, Mapping):
            return False
        prop = props.get(key)
        if not isinstance(prop, Mapping):
            return False
        expected = prop.get("type")
        if isinstance(expected, list):
            expected = next((item for item in expected if item != "null"), None)
        if expected != "string":
            return False
        # 枚举字段会被规范化改写大小写，不流式
        return not isinstance(prop.get("enum"), list)

    def _emit_args_fragment(
        self, record: dict[str, Any], chunks: list[str], fragment: str
    ) -> None:
        if not fragment:
            return
        record["streamed"] = str(record.get("streamed") or "") + fragment
        self._start(chunks)
        chunks.append(
            self._chunk(
                {
                    "tool_calls": [
                        {
                            "index": record["index"],
                            "function": {"arguments": fragment},
                        }
                    ]
                }
            )
        )

    def _stream_call_params(
        self, data: Mapping[str, Any], chunks: list[str]
    ) -> None:
        """V5 结构化参数快照：只把字符串字段按增量发给客户端。

        数值、布尔、对象等字段留到 tool_call_done 按 schema 规范化后补发，
        避免空串占位和类型错误被客户端拒绝；流式字段在 JSON 里保持未闭合，
        直到收尾才闭合并补齐其余字段，模型乱序追加也能接上。
        """

        if not self.stream_tool_args:
            return
        call_id = str(data.get("id") or data.get("call_id") or "")
        name = str(data.get("name") or "")
        fields = data.get("params")
        if not call_id or not isinstance(fields, Mapping):
            return
        record = self._ensure_stream_record(call_id, name, chunks)
        if record is None:
            return
        name = str(record.get("name") or name)
        if name not in self.tool_schemas:
            return
        seen = record.setdefault("seen", {})
        streamed_values = record.setdefault("streamed_values", {})
        order = record.setdefault("streamed_order", [])
        open_key = str(record.get("open_key") or "")
        grew: list[tuple[str, str]] = []
        for key, value in fields.items():
            if not isinstance(value, str):
                continue
            key = str(key)
            previous = seen.get(key)
            seen[key] = len(value)
            if previous is not None and len(value) <= previous:
                continue
            if key in streamed_values and key != open_key:
                # 已经关闭的字段又变长：已发出的 JSON 无法回改，收尾时记日志
                continue
            if not self._streamable_field(name, key):
                continue
            grew.append((key, value))
        for key, value in grew:
            if not value:
                continue
            if key == open_key:
                emitted = str(streamed_values.get(key) or "")
                if not value.startswith(emitted) or len(value) <= len(emitted):
                    continue
                streamed_values[key] = value
                self._emit_args_fragment(
                    record,
                    chunks,
                    self._json_string_fragment(value[len(emitted):]),
                )
                continue
            if key in streamed_values:
                continue
            fragment = '"' if open_key else "{"
            if order:
                fragment += ","
            fragment += json.dumps(key, ensure_ascii=False) + ':"'
            fragment += self._json_string_fragment(value)
            order.append(key)
            streamed_values[key] = value
            record["open_key"] = key
            open_key = key
            self._emit_args_fragment(record, chunks, fragment)

    def _finish_streamed_arguments(
        self,
        record: dict[str, Any],
        parsed: Mapping[str, Any],
        name: str,
    ) -> str:
        """把流式前缀闭合、补齐剩余字段，返回要追加的尾部片段。"""

        open_key = str(record.get("open_key") or "")
        streamed_values = record.get("streamed_values") or {}
        order = record.get("streamed_order") or []
        suffix = ""
        for key in order:
            if key == open_key:
                continue
            if parsed.get(key) != streamed_values.get(key):
                logger.warning(
                    "v5 streamed arguments changed after close model=%s name=%s key=%s",
                    self.model,
                    name,
                    key,
                )
        if open_key:
            final_value = parsed.get(open_key)
            emitted = str(streamed_values.get(open_key) or "")
            if isinstance(final_value, str) and final_value.startswith(emitted):
                suffix += self._json_string_fragment(final_value[len(emitted):])
            else:
                logger.warning(
                    "v5 streamed arguments changed after close model=%s name=%s key=%s",
                    self.model,
                    name,
                    open_key,
                )
            suffix += '"'
        emitted_keys = set(streamed_values)
        for key, value in parsed.items():
            if key in emitted_keys:
                continue
            suffix += (
                ","
                + json.dumps(str(key), ensure_ascii=False)
                + ":"
                + json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            )
        suffix += "}"
        return suffix

    def _stream_call_done(
        self, data: Mapping[str, Any], chunks: list[str]
    ) -> None:
        call_id = str(data.get("id") or data.get("call_id") or "")
        record = self._stream_calls.get(call_id)
        if record is None:
            name = str(data.get("name") or "")
            if not call_id or not name:
                return
            record = {
                "name": name,
                "args": "",
                "index": self._assign_index(call_id),
            }
            self._stream_calls[call_id] = record
        if record.get("added"):
            return
        name = str(data.get("name") or record.get("name") or "")
        arguments = data.get("arguments")
        if not isinstance(arguments, str) or not arguments:
            arguments = str(record.get("args") or "{}")
        # 参数增量只在本地累积、从未下发，最终参数一律以 tool_call_done 为准：
        # 增量写入器丢了片段时两者会不同，原生层已换成合并后的完整参数。
        try:
            parsed = json.loads(arguments or "{}")
        except ValueError:
            self.invalid_tool_arguments = True
            logger.warning(
                "v5 streamed tool call has invalid arguments model=%s name=%s",
                self.model,
                name,
            )
            return
        if not isinstance(parsed, Mapping):
            self.invalid_tool_arguments = True
            logger.warning(
                "v5 streamed tool call arguments is not an object model=%s name=%s",
                self.model,
                name,
            )
            return
        if self.tool_schemas and name not in self.tool_schemas:
            return
        schema = self.tool_schemas.get(name)
        if schema is not None:
            try:
                parsed = ide_chat.normalize_tool_arguments(
                    name, parsed, schema, strict=self.strict_tool_args
                )
            except ValueError as exc:
                self.invalid_tool_arguments = True
                logger.warning(
                    "v5 streamed tool call invalid arguments model=%s name=%s: %s",
                    self.model,
                    name,
                    exc,
                )
                return
        if call_id not in self._opened_calls:
            self._open_call(
                {"tool_call": {"id": call_id, "name": name}}, chunks
            )
            if call_id not in self._opened_calls:
                return
        if str(record.get("streamed") or ""):
            suffix = self._finish_streamed_arguments(record, parsed, name)
            self._emit_args_fragment(record, chunks, suffix)
            arguments = str(record.get("streamed") or "")
        else:
            arguments = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
            self._start(chunks)
            chunks.append(
                self._chunk(
                    {
                        "tool_calls": [
                            {
                                "index": record["index"],
                                "function": {"arguments": arguments},
                            }
                        ]
                    }
                )
            )
        record["added"] = True
        record["args"] = arguments
        call = {
            "id": call_id,
            "type": "function",
            "function": {
                "name": name,
                "arguments": arguments,
            },
        }
        self.calls.append(call)
        self._emitted_call_indexes.add(len(self.calls) - 1)

    def _open_call(self, data: Mapping[str, Any], chunks: list[str]) -> None:
        """原生通道提前下发的调用头：只发 id、名称和空参数。

        参数是累计快照，提前按字发作会把中间态拼进客户端；这里只抢时间
        让客户端先看到要调用哪个工具，参数留给 finalize 整段补齐。
        """

        item = data.get("tool_call")
        if not isinstance(item, Mapping):
            item = data
        call_id = str(item.get("id") or "")
        name = str(item.get("name") or "")
        if not call_id or not name or call_id in self._opened_calls:
            return
        if self.tool_schemas:
            if name not in self.tool_schemas:
                # 未声明的工具在 _expand_calls 里本来就会被丢弃，不提前开
                return
        elif not self.tools_expected:
            # 没声明任何工具（只带图片的原生请求）：不开调用头
            return
        self._opened_calls.add(call_id)
        index = self._assign_index(call_id)
        self._start(chunks)
        chunks.append(
            self._chunk(
                {
                    "tool_calls": [
                        {
                            "index": index,
                            "id": call_id,
                            "type": "function",
                            "function": {"name": name, "arguments": ""},
                        }
                    ]
                }
            )
        )

    def _add_call(
        self,
        name: str,
        arguments: Any,
        call_id: str = "",
    ) -> Optional[dict[str, Any]]:
        schema = self.tool_schemas.get(name)
        if schema is not None:
            try:
                arguments = ide_chat.normalize_tool_arguments(
                    name,
                    arguments,
                    schema,
                    strict=self.strict_tool_args,
                )
            except ValueError as exc:
                # 输出额度耗尽时参数会被截断，长参数工具最容易出现；模型写坏
                # JSON 也走这里。丢弃这条调用、按未完成收尾，客户端还能重试；
                # 升级成 400 会让整轮对话直接失败，且 400 不会重试。
                self.invalid_tool_arguments = True
                logger.warning(
                    "dropped tool call with invalid arguments name=%s: %s",
                    name,
                    exc,
                )
                return None
        elif not isinstance(arguments, Mapping):
            arguments = {"value": arguments}
        key = json.dumps(
            {"name": name, "arguments": arguments}, sort_keys=True, ensure_ascii=False
        )
        if call_id:
            # 上游给了独立 toolcall_id 时，同名同参也可能是合法的并行重复
            # 调用（同一命令跑两遍）；按签名去重会吞掉调用，续接时少回灌
            # 一个结果。只丢同一 id 的重复项，以及已被无 id 版本收录的调用。
            ids = self._signature_ids.setdefault(key, set())
            if call_id in ids or key in self._call_keys:
                return None
            ids.add(call_id)
        else:
            if key in self._call_keys or key in self._signature_ids:
                return None
            self._call_keys.add(key)
        call = {
            "id": call_id or _tool_call_id(len(self.calls), name, arguments, self.id),
            "type": "function",
            "function": {
                "name": name,
                "arguments": json.dumps(
                    arguments, ensure_ascii=False, separators=(",", ":")
                ),
            },
        }
        self.calls.append(call)
        return call

    def _expand_calls(
        self, name: str, arguments: Any
    ) -> list[tuple[str, Any]]:
        """把模型自造的调用映射回客户端真正声明过的工具。

        模型会凭训练记忆编出 ``tool_name``、``multi_tool_use.parallel`` 这类
        本请求里根本没声明的工具；原样下发只会让客户端报“未知工具”。这里把
        常见的并行包装拆成内部调用，其余未声明的名字一律丢弃。
        """

        if not self.tool_schemas:
            if not self.tools_expected:
                # 没声明任何工具（原生通道只为图片而开）：模型自造的调用不能
                # 透传，客户端那里没有这个工具，只会报「未知工具」。
                logger.info(
                    "dropped tool call without declared tools model=%s name=%s",
                    self.model,
                    name,
                )
                return []
            return [(name, arguments)]
        if name in self.tool_schemas:
            return [(name, arguments)]
        lowered = name.lower()
        if lowered in {"multi_tool_use.parallel", "multi_tool_use", "parallel"}:
            uses = arguments.get("tool_uses") if isinstance(arguments, Mapping) else None
            if isinstance(uses, str):
                try:
                    uses = json.loads(uses)
                except ValueError:
                    uses = None
            expanded: list[tuple[str, Any]] = []
            if isinstance(uses, list):
                for item in uses:
                    if not isinstance(item, Mapping):
                        continue
                    recipient = str(
                        item.get("recipient_name")
                        or item.get("name")
                        or item.get("tool_name")
                        or ""
                    )
                    recipient = recipient.rsplit(".", 1)[-1]
                    if recipient not in self.tool_schemas:
                        continue
                    params = item.get("parameters")
                    if params is None:
                        params = item.get("arguments")
                    expanded.append((recipient, params if params is not None else {}))
            if expanded:
                return expanded
        matches = [key for key in self.tool_schemas if key.lower() == lowered]
        if len(matches) == 1:
            return [(matches[0], arguments)]
        # 未声明的名字直接丢弃，但要留痕：分不清是模型乱造工具还是解析误读。
        logger.info(
            "dropped undeclared tool name model=%s name=%s", self.model, name
        )
        return []

    def _add_expanded(
        self, name: str, arguments: Any, call_id: str = ""
    ) -> list[dict[str, Any]]:
        added: list[dict[str, Any]] = []
        for item_name, item_args in self._expand_calls(name, arguments):
            call = self._add_call(item_name, item_args, call_id)
            if call is not None:
                added.append(call)
        return added

    def _native_calls(self, data: Mapping[str, Any]) -> None:
        raw = data.get("tool_calls")
        if not isinstance(raw, list):
            raw = data.get("tool_call_info")
            if isinstance(raw, Mapping):
                raw = [raw]
        if not isinstance(raw, list):
            return
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            function = item.get("function") if isinstance(item.get("function"), Mapping) else item
            name = ide_chat._call_field_name(item, function)
            if not name:
                continue
            arguments = ide_chat._call_field_arguments(item, function)
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    pass
            call_id = str(
                item.get("id") or item.get("tool_call_id") or item.get("toolCallId") or ""
            )
            if call_id:
                # 同一个 toolcall_id 可能随多个事件重复出现（原生通道收尾时
                # 会再 flush 一次），按 id 丢掉重复项。
                if call_id in self._native_call_ids:
                    continue
                self._native_call_ids.add(call_id)
            self._add_expanded(name, arguments, call_id)

    def _emit_visible(self, chunks: list[str], fragment: str = "") -> None:
        # 纯文本片段不可能含有桥接标记的起点（标记都以 "<"、反引号或历史
        # 回声的 "[" 开头），可以直接下发，不必把累积全文重新扫一遍。长输出
        # 下逐帧全量重扫是 O(n²)，长会话会越写越慢。
        if (
            fragment
            and not self.filter.incomplete
            and not self.filter.native_incomplete
            # 过滤器可能扣着上一帧尾部的标记前缀没发，这时不能再走快路，
            # 否则后面的碎片会绕过过滤直接漏成正文。
            and len(self.visible) == len(self.response.text) - len(fragment)
            and not any(char in fragment for char in "<`[")
        ):
            snippet = self._clip(fragment)
            self.visible += fragment
            if not snippet:
                return
            self.emitted_text += snippet
            self._start(chunks)
            self.emitted_content = True
            chunks.append(self._chunk({"content": snippet}))
            return
        new_calls: list[dict[str, Any]]
        visible, new_calls = self.filter.feed(self.response.text)
        if visible.startswith(self.visible):
            delta = visible[len(self.visible) :]
            self.visible = visible
        elif self.visible.startswith(visible):
            delta = ""
        else:
            common = 0
            limit = min(len(self.visible), len(visible))
            while common < limit and self.visible[common] == visible[common]:
                common += 1
            delta = visible[common:]
            self.visible = visible
        if delta:
            snippet = self._clip(delta)
            if snippet:
                self.emitted_text += snippet
                self._start(chunks)
                self.emitted_content = True
                chunks.append(self._chunk({"content": snippet}))
        for call in new_calls:
            for added in self._add_expanded(
                str(call.get("name") or ""), call.get("arguments") or {}
            ):
                position = self.calls.index(added)
                if position in self._emitted_call_indexes:
                    continue
                self._start(chunks)
                self._emitted_call_indexes.add(position)
                index = self._assign_index(str(added.get("id") or ""))
                chunks.append(
                    self._chunk(
                        {
                            "tool_calls": [
                                {
                                    "index": index,
                                    "id": added["id"],
                                    "type": "function",
                                    "function": added["function"],
                                }
                            ]
                        }
                    )
                )

    def feed(self, event: Mapping[str, Any]) -> list[str]:
        chunks: list[str] = []
        name = str(event.get("event") or "")
        data = event.get("data")
        if not isinstance(data, Mapping):
            return chunks
        if name == "error":
            message = str(data.get("message") or data.get("error") or "upstream error")
            code = data.get("code")
            if code not in (None, "", 0):
                message = f"{message} (code {code})"
            raise UpstreamError(
                message,
                status_code=_upstream_error_status(data),
                account_fault=_upstream_account_fault(data),
                code=str(code or ""),
            )
        if name == "token_usage":
            self.usage = map_usage(data.get("usage") or data)
            return chunks
        if name == "request_wait_in_queue":
            self.queue_seen = True
            return chunks
        if name == "queue_continue":
            # The upstream asked the client to retry the same queued request.
            # Do not silently finish with an empty assistant turn.
            self.queue_continue = True
            self.queue_seen = True
            return chunks
        if name == "content_security":
            self.content_filtered = True
            return chunks
        if name == "done" or data.get("event") == "done":
            self.saw_done = True
            reason = str(data.get("finish_reason") or "")
            if reason:
                self.finish_reason = _normalize_finish_reason(reason)
            return chunks
        if name in {"workflow_finish", "turn_completion"}:
            # Agent/Solo streams can terminate with these events instead of
            # the chat_v3 ``done`` event.
            self.saw_done = True
            reason = str(data.get("finish_reason") or "")
            if reason:
                self.finish_reason = _normalize_finish_reason(reason)
            return chunks
        if name in {"text_delta"}:
            delta = self.response.add_delta(data.get("delta"))
            if delta:
                self._emit_visible(chunks, delta)
            return chunks
        if name in {"reasoning_delta"}:
            delta = self.reasoning.add_delta(data.get("delta"))
            if delta:
                self._start(chunks)
                self.emitted_reasoning = True
                chunks.append(self._chunk({"reasoning_content": delta}))
            return chunks
        if name == "extra_info":
            self._feed_extra_info(data, chunks)
            return chunks
        if name == "thought":
            fragment = (
                data.get("thought")
                or data.get("reasoning_content")
                or data.get("content")
                or data.get("text")
            )
            if isinstance(fragment, str) and fragment:
                if fragment.startswith(self.reasoning.text):
                    delta = self.reasoning.add(fragment)
                else:
                    delta = self.reasoning.add_delta(fragment)
                if delta:
                    self._start(chunks)
                    self.emitted_reasoning = True
                    chunks.append(self._chunk({"reasoning_content": delta}))
            return chunks
        if name == "output":
            phase = str(data.get("phase") or "").lower()
            fragment = data.get("response")
            if isinstance(fragment, str) and fragment:
                if phase in {"thinking", "reasoning", "thought", "analysis"}:
                    delta = self.reasoning.add_delta(fragment)
                    if delta:
                        self._start(chunks)
                        self.emitted_reasoning = True
                        chunks.append(self._chunk({"reasoning_content": delta}))
                else:
                    self.response.add_delta(fragment)
                    self._emit_visible(chunks, fragment)
            reasoning = data.get("reasoning_content")
            if isinstance(reasoning, str) and reasoning:
                delta = self.reasoning.add_delta(reasoning)
                if delta:
                    self._start(chunks)
                    self.emitted_reasoning = True
                    chunks.append(self._chunk({"reasoning_content": delta}))
            self._native_calls(data)
            if data.get("usage"):
                self.usage = map_usage(data.get("usage"))
            return chunks
        if name == "tool_call_start":
            self._open_call(data, chunks)
            return chunks
        if name == "tool_call_delta":
            self._stream_call_delta(data, chunks)
            return chunks
        if name == "tool_call_params":
            self._stream_call_params(data, chunks)
            return chunks
        if name == "tool_call_done":
            self._stream_call_done(data, chunks)
            return chunks
        if name == "tool_call":
            self._native_calls(data)
            return chunks
        return chunks

    def _feed_extra_info(self, data: Mapping[str, Any], chunks: list[str]) -> None:
        """Use the final reasoning snapshot only when no delta was streamed."""

        if self.reasoning.text:
            return
        content = data.get("content")
        if not isinstance(content, str) or not content.strip():
            return
        try:
            parsed = json.loads(content)
        except ValueError:
            return
        if not isinstance(parsed, Mapping):
            return
        reasoning = parsed.get("reasoning_content")
        if not isinstance(reasoning, str) or not reasoning:
            return
        self.reasoning.text = reasoning
        self._start(chunks)
        self.emitted_reasoning = True
        chunks.append(self._chunk({"reasoning_content": reasoning}))

    def _finalize_calls(self) -> str:
        visible, new_calls = self.filter.feed(self.response.text, final=True)
        incomplete = self.filter.incomplete
        if incomplete:
            salvaged = ide_chat._parse_tool_block(incomplete)
            if salvaged:
                new_calls.extend(salvaged)
            elif "{" in incomplete or len(incomplete) >= 8:
                # 长上下文里思考会占掉大部分输出额度，工具调用写到一半就断。
                # 丢弃这条残缺调用、保留已输出的正文，比整轮 502 有用：
                # 客户端至少能看到模型说了什么，下一轮还能重试。
                self.dropped_truncated_call = True
                logger.warning(
                    "dropped truncated tool call payload (%d chars)",
                    len(incomplete),
                )
        native = self.filter.native_incomplete
        if native:
            salvaged = ide_chat._parse_json_tool_calls(native)
            if not salvaged:
                salvaged = ide_chat._salvage_native_xml(native)
            if salvaged:
                new_calls.extend(salvaged)
            elif (
                self.filter.native_truncated
                or "{" in native
                or ide_chat._looks_like_call_attempt(native)
            ):
                # 认得出是调用标记（哪怕只写了一半）就不能当正文漏给用户：
                # 优先丢弃并按截断处理，客户端至少能重试。
                self.dropped_truncated_call = True
                logger.warning(
                    "dropped truncated native tool call payload (%d chars)",
                    len(native),
                )
            else:
                # A call marker quoted in prose is text, not an interrupted call.
                visible += native
        # 模型偶尔不写桥接标记，直接把一次调用的参数对象放进 ```json 围栏。
        # 只在参数与本次声明的工具 schema 唯一吻合时还原——普通 JSON 回答不
        # 会被当成调用；匹配到多个（如 Bash 与 Shell 同参）只标记可疑，交给
        # finalize 决定这一轮不能以致 stop 结束。
        visible, fenced_calls, suspicious = ide_chat.recover_fenced_json_calls(
            visible, self.tool_schemas
        )
        if fenced_calls:
            new_calls.extend(fenced_calls)
            self.recovered_calls += len(fenced_calls)
            logger.info(
                "recovered %d fenced tool call(s) model=%s",
                len(fenced_calls),
                self.model,
            )
        if suspicious:
            self.bare_call_attempt = True
        # 有些模型把调用写进 reasoning_content 而正文为空。不回收的话客户端
        # 只看到思考内容、本轮没有任何工具执行，同样会被当成正常完成。
        if self.tools_expected and not self.calls and self.reasoning.text.strip():
            reasoning_calls, reasoning_suspicious = self._calls_from_reasoning()
            if reasoning_calls:
                new_calls.extend(reasoning_calls)
                self.recovered_calls += len(reasoning_calls)
                self.recovered_from_reasoning = True
                logger.info(
                    "recovered %d tool call(s) from reasoning model=%s",
                    len(reasoning_calls),
                    self.model,
                )
            if reasoning_suspicious:
                self.bare_call_attempt = True
        delta = ""
        if visible.startswith(self.visible):
            delta = visible[len(self.visible) :]
        elif not self.visible.startswith(visible):
            common = 0
            limit = min(len(self.visible), len(visible))
            while common < limit and self.visible[common] == visible[common]:
                common += 1
            delta = visible[common:]
        self.visible = visible
        for call in new_calls:
            self._add_expanded(
                str(call.get("name") or ""), call.get("arguments") or {}
            )
        return delta

    def _calls_from_reasoning(self) -> tuple[list[dict[str, Any]], bool]:
        """回收模型写在 reasoning_content 里的调用。"""

        text = self.reasoning.text
        if not text.strip():
            return [], False
        scanner = ToolBlockFilter(allow_tool_calls=True)
        _visible, calls = scanner.feed(text, final=True)
        _clean, fenced, suspicious = ide_chat.recover_fenced_json_calls(
            text, self.tool_schemas
        )
        recovered = calls + fenced
        if self.tool_schemas:
            # 只在本次声明过的工具里认，避免把思考里引用的示例当调用。
            recovered = [
                call
                for call in recovered
                if str(call.get("name") or "") in self.tool_schemas
            ]
        return recovered, suspicious

    def _finish_reason(self) -> str:
        finish = (
            "tool_calls"
            if self.calls
            else (
                "content_filter"
                if self.content_filtered
                else self.finish_reason or "stop"
            )
        )
        if finish not in {"stop", "length", "content_filter", "tool_calls"}:
            finish = "stop"
        if finish == "stop" and self.truncated:
            # 下游给了 max_tokens，网关按额度截断了下发内容，标 length
            finish = "length"
        if finish == "stop" and (
            self.dropped_truncated_call
            or self.bare_call_attempt
            or self.invalid_tool_arguments
        ):
            # 有正文但没有可用调用时返回 stop，客户端会当作任务完成；改成
            # length 让客户端知道这一轮没写完，可以继续而不是静默结束。
            finish = "length"
        return finish

    def finalize(self) -> list[str]:
        chunks: list[str] = []
        delta = self._finalize_calls()
        if self.tools_expected:
            # 统计模型实际用了哪种调用写法，方便判断哪些兼容分支还有用。
            logger.info(
                "tool format model=%s fmt=%s calls=%d",
                self.model,
                ide_chat.detect_tool_format(self.response.text),
                len(self.calls),
            )
        if delta:
            self._start(chunks)
            self.emitted_content = True
            chunks.append(self._chunk({"content": delta}))
        if not self.started:
            self._start(chunks)
        for position, call in enumerate(self.calls):
            if position in self._emitted_call_indexes:
                continue
            self._emitted_call_indexes.add(position)
            call_id = str(call.get("id") or "")
            index = self._assign_index(call_id)
            if call_id and call_id in self._opened_calls:
                # 调用头已提前下发，这里只补参数：再发一次 id/name 会让部分
                # 客户端把它当成第二个调用。
                chunks.append(
                    self._chunk(
                        {
                            "tool_calls": [
                                {
                                    "index": index,
                                    "function": {
                                        "arguments": call["function"]["arguments"]
                                    },
                                }
                            ]
                        }
                    )
                )
                continue
            chunks.append(
                self._chunk(
                    {
                        "tool_calls": [
                            {
                                "index": index,
                                "id": call["id"],
                                "type": "function",
                                "function": call["function"],
                            }
                        ]
                    }
                )
            )
        if not self.saw_done:
            if self.content_filtered:
                pass
            elif self.queue_continue:
                raise UpstreamError(
                    "upstream requested a queued retry before completing the turn",
                    status_code=503,
                    account_fault=False,
                )
            else:
                raise UpstreamError(
                    "upstream stream ended before the done event", status_code=502
                )
        if self.tools_required and not self.calls:
            raise UpstreamError(
                "model did not call a required tool", account_fault=False
            )
        if (
            self.reasoning_as_content
            and not self.calls
            and not self.emitted_content
            and not self.content_filtered
            and bool(self.reasoning.text.strip())
        ):
            if self.tools_expected:
                # 带工具却只出思考：模型忘了发起调用。镜像成正文会让客户端
                # 把这段思考当成最终答案（长上下文里思考还可能被输出额度
                # 截断），只能报错交给重试或换号。
                logger.warning(
                    "reasoning but no tool call model=%s chars=%d",
                    self.model,
                    len(self.reasoning.text),
                )
                raise UpstreamError(
                    "model returned reasoning but no tool call",
                    account_fault=False,
                )
            # Some reasoning-only models put the entire useful answer in the
            # reasoning channel.  Clients that only render ``content`` would
            # otherwise show an empty reply.  Mirror the final reasoning as
            # content only when there is no answer text and no tool call.
            mirrored = self._clip(self.reasoning.text)
            if mirrored:
                self._start(chunks)
                self.visible = mirrored
                self.emitted_text = mirrored
                self.emitted_content = True
                chunks.append(self._chunk({"content": mirrored}))
        if (
            (self.dropped_truncated_call or self.invalid_tool_arguments)
            and not self.calls
            and not self.emitted_content
            and not self.content_filtered
        ):
            # 调用被丢弃后什么都没剩下，说明这一轮确实没产出可用内容；
            # 截断和参数写坏分开报，方便定位是输出额度不够还是模型输出坏了。
            raise UpstreamError(
                (
                    "tool call output was truncated before completion"
                    if self.dropped_truncated_call
                    else "model returned a tool call with invalid arguments"
                ),
                account_fault=False,
            )
        if (
            self.bare_call_attempt
            and not self.calls
            and not self.emitted_content
            and not self.content_filtered
        ):
            # 认得出是调用尝试、但参数无法唯一映射到声明过的工具：报明确
            # 错误，避免客户端看到正文就以为什么都做完了。
            raise UpstreamError(
                "model returned an unrecognized tool call", account_fault=False
            )
        if (
            self.tools_expected
            and not self.calls
            and not self.emitted_content
            and not self.emitted_reasoning
            and not self.content_filtered
        ):
            raise UpstreamError(
                "model returned neither text nor a tool call", account_fault=False
            )
        finish = self._finish_reason()
        if not self.emitted_content and not self.calls and not self.emitted_reasoning:
            chunks.append(self._chunk({"content": ""}))
        chunks.append(
            self._chunk({}, finish_reason=finish, usage=self.client_usage())
        )
        chunks.append("data: [DONE]\n\n")
        return chunks

    def client_usage(self) -> Optional[dict[str, Any]]:
        """返回给客户端的用量。

        输入 token 不低于这次请求自身的规模估算：客户端靠它判断何时压缩自己的
        上下文，而上游压缩过历史或只按单轮统计时报出来的数会偏小，报小了客户端
        就压得晚，所以这里宁可偏大。记账仍用 ``self.usage`` 里上游报的数字。
        """

        usage = self.usage
        if not isinstance(usage, Mapping) or self.input_floor <= 0:
            return usage
        prompt = int(usage.get("prompt_tokens") or 0)
        if prompt >= self.input_floor:
            return usage
        adjusted = dict(usage)
        adjusted["prompt_tokens"] = self.input_floor
        adjusted["total_tokens"] = self.input_floor + int(
            usage.get("completion_tokens") or 0
        )
        details = usage.get("prompt_tokens_details")
        if isinstance(details, Mapping):
            adjusted["prompt_tokens_details"] = dict(
                details,
                cached_tokens=min(
                    int(details.get("cached_tokens") or 0), self.input_floor
                ),
            )
        return adjusted

    def terminal(self, reason: str = "") -> str:
        """错误收尾用：一个只带 finish_reason 的空 chunk。

        错误事件本身没有收尾标记，只发 error + [DONE] 时部分客户端会一直
        停在「思考中」。补这个块让它们按协议结束本轮，错误信息照旧下发。
        """

        return self._chunk({}, finish_reason=reason or self.finish_reason or "stop")

    def message(self) -> dict[str, Any]:
        message: dict[str, Any] = {
            "role": "assistant",
            # 没设输出上限时用过滤后的完整正文；设了就用实际下发的截断文本
            "content": (
                self.emitted_text if self.max_tokens > 0 else self.visible
            )
            or None,
        }
        if self.reasoning.text.strip():
            message["reasoning_content"] = self.reasoning.text
        if self.calls:
            message["tool_calls"] = self.calls
        return message

    def result(self) -> dict[str, Any]:
        finish = self._finish_reason()
        return {
            "id": self.id,
            "object": "chat.completion",
            "created": self.created,
            "model": self.model,
            "system_fingerprint": _system_fingerprint(self.model),
            "choices": [
                {
                    "index": 0,
                    "message": self.message(),
                    "finish_reason": finish,
                    "logprobs": None,
                }
            ],
            "usage": self.client_usage(),
        }


_UPSTREAM_STATUS_RE = re.compile(r"error code[:\s]+(\d{3})")

# 上游业务码分类（码表来自客户端 3.4.30 判定 + 云端真实报错）。
# 请求侧问题：模型不存在、参数非法、请求体过大——换号没用，也不该冷却账号。
_REQUEST_CODES = {"400", "4001", "4023", "1005", "413"}
# 繁忙/瞬时：排队重试、服务暂不可用——可以换号，但账号本身是好的。
_BUSY_CODES = {"991210", "9090"}
# 非账号故障：模型服务、签名、网络、自定义模型连通性。
_NON_ACCOUNT_CODES = _REQUEST_CODES | _BUSY_CODES | {
    "3003",
    "9102",
    "400006",
    "400007",
    "400008",
    "995000",
}
_REQUEST_MARKERS = (
    "param is invalid",
    "invalid param",
    "invalidparameter",
    "invalid_parameter",
    "invalid_request_error",
    "model is unknown",
    "config item is empty",
    "failed to select model",
    "model service is unavailable",
)


def _upstream_error_status(data: Mapping[str, Any]) -> int:
    """Classify an upstream SSE error as a request or account problem."""

    code = str(data.get("code") or "")
    message = str(data.get("message") or data.get("error") or "").lower()
    if code in {"401", "403"}:
        return int(code)
    # 客户端把 1002 归为 auth；1001 是“无法验证你”，20403 是设备不匹配。
    if code in {"1001", "1002", "20403"}:
        return 401
    if code == "429":
        return 429
    if code in _REQUEST_CODES or any(marker in message for marker in _REQUEST_MARKERS):
        return 400
    # The provider's own error is often wrapped in the SSE message text.
    embedded = _UPSTREAM_STATUS_RE.search(message)
    if embedded:
        status = int(embedded.group(1))
        if 400 <= status < 500 and status not in {401, 403, 408, 429}:
            return 400
        if status in {401, 403, 429}:
            return status
    if code in _BUSY_CODES:
        return 503
    return 502


def _upstream_account_fault(data: Mapping[str, Any]) -> bool:
    """这次失败该不该算到账号头上；算才进冷却或重登。"""

    code = str(data.get("code") or "")
    if code in _NON_ACCOUNT_CODES:
        return False
    message = str(data.get("message") or data.get("error") or "").lower()
    if any(marker in message for marker in _REQUEST_MARKERS):
        return False
    return True


async def _chain_events(
    head: list[dict[str, Any]], rest: AsyncIterator[dict[str, Any]]
) -> AsyncIterator[dict[str, Any]]:
    """先吐出已经预读的事件，再接着读剩下的流。"""

    for event in head:
        yield event
    async for event in rest:
        yield event


QUEUE_NOTICE = "上游模型繁忙，等待返回…"


async def _queue_notice_stream(
    rest: AsyncIterator[dict[str, Any]], notice: str = QUEUE_NOTICE
) -> AsyncIterator[dict[str, Any]]:
    """上游要求排队时，先给客户端一条提示，不要对着空白等首字。

    排队通知本身不是载荷，预检会一直等到有内容为止（实测能超过 60 秒）；
    这里在第一条排队通知之后再补一条思考提示，它本身就是载荷，预检立即
    结束、响应头随之下发。只提示一次，正文和历史都不受影响。
    """

    announced = False
    async for event in rest:
        if not announced and str(event.get("event") or "") == "request_wait_in_queue":
            announced = True
            yield {"event": "reasoning_delta", "data": {"delta": notice}}
        yield event


async def _preflight_stream(
    stream: AsyncIterator[dict[str, Any]],
    timeout: int,
) -> tuple[list[dict[str, Any]], bool]:
    """Buffer until the first payload, treating a bare finish as empty."""

    buffered: list[dict[str, Any]] = []
    # 排队通知不占用 20 个事件的预检预算，否则排满 20 次就会被当成空响应。
    budget = 20
    guard = 0
    queue_seen = False
    while budget > 0 and guard < 500:
        guard += 1
        try:
            # 排队之后不再套首字超时：上游只是忙，继续等，不换号也不冷却。
            # 超时会取消 __anext__，等于把上游流关掉，排队就白排了。
            if queue_seen:
                event = await stream.__anext__()
            else:
                event = await asyncio.wait_for(stream.__anext__(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise UpstreamError(
                f"upstream first token timeout after {timeout}s",
                status_code=504,
            ) from exc
        except StopAsyncIteration:
            return buffered, False
        buffered.append(event)
        name = str(event.get("event") or "")
        data = event.get("data") if isinstance(event.get("data"), Mapping) else {}
        if name == "request_wait_in_queue":
            queue_seen = True
            continue
        budget -= 1
        if name == "error":
            code = str(data.get("code") or "")
            message = str(data.get("message") or data.get("error") or "upstream error")
            # 首字前就把码拼上：文本通道的 4031 / 1005 原本只剩一句
            # “upstream error”，下游无法区分是账号失去模型还是普通 5xx。
            if code:
                message = f"{message} (code {code})"
            raise UpstreamError(
                message,
                status_code=_upstream_error_status(data),
                account_fault=_upstream_account_fault(data),
                code=code,
            )
        if name == "queue_continue":
            raise UpstreamError(
                "upstream requested a queued retry before first token",
                status_code=503,
                account_fault=False,
            )
        if name in {"done", "workflow_finish", "turn_completion"}:
            # A terminal event before any payload means the model produced
            # nothing.  Let the caller retry on another account.
            return buffered, False
        if name == "output":
            if any(
                data.get(key)
                for key in (
                    "response",
                    "reasoning_content",
                    "tool_calls",
                    "multimodal_contents",
                )
            ):
                return buffered, True
            continue
        if name in {"text_delta", "reasoning_delta", "thought"}:
            fragment = (
                data.get("delta")
                or data.get("thought")
                or data.get("content")
                or data.get("text")
                or data.get("response")
            )
            if isinstance(fragment, str) and fragment:
                return buffered, True
            continue
        if name == "tool_call_start":
            # 原生通道提前下发的调用头：对下游已经是一个可见的载荷，
            # 不能继续等整轮收尾才下响应头。
            if data.get("tool_call"):
                return buffered, True
            continue
        if name == "tool_call_delta":
            if data.get("arguments_delta") or data.get("id"):
                return buffered, True
            continue
        if name == "tool_call":
            if data.get("tool_calls") or data.get("tool_call_info"):
                return buffered, True
            continue
        if name == "content_security":
            return buffered, True
    return buffered, True


async def _inline_remote_images(messages: Any, transport: Any = None) -> None:
    """把消息里的 http(s) 图片直链下载成 data URL，就地替换。

    原生通道本来就会下载；提前统一做一次，回退文本通道时图片同样能进
    上游。下载失败保留原地址，不阻断请求。
    """

    if not isinstance(messages, list):
        return
    targets: list[tuple[dict[str, Any], int, str]] = []
    urls: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for position, part in enumerate(content):
            if not isinstance(part, Mapping):
                continue
            url = ide_chat.image_block_url(part)
            if not url.startswith(("http://", "https://")):
                continue
            targets.append((message, position, url))
            if url not in urls:
                urls.append(url)
    if not urls:
        return
    results = await asyncio.gather(
        *(ide_upload.remote_image_data_url(url, transport=transport) for url in urls),
        return_exceptions=True,
    )
    resolved = {
        url: value
        for url, value in zip(urls, results)
        if isinstance(value, str) and value
    }
    if not resolved:
        return
    for message, position, url in targets:
        data_url = resolved.get(url)
        if not data_url:
            continue
        content = message.get("content")
        if not isinstance(content, list) or position >= len(content):
            continue
        # 统一成上游认识的嵌套 image_url，原生与文本通道都按这个形状取图
        content[position] = {"type": "image_url", "image_url": {"url": data_url}}


def create_openai_router(
    *,
    config: Any,
    accounts: Any,
    api_keys: Any,
    refresher: Any,
    transport: Any,
    ensure_device: Callable[[Any, str, Any], Any],
    # 目录是全局快照，只读；刷新由 maintenance 的每日轮询任务负责
    model_catalog_for: Callable[..., Optional[dict[str, Any]]],
    account_router: Optional[AccountRouter] = None,
    async_client: Optional[httpx.AsyncClient] = None,
    media: Any = None,
    version: str = "",
    started_at: int = 0,
) -> APIRouter:
    router = APIRouter()
    if account_router is None:
        account_router = AccountRouter(
            accounts,
            affinity_ttl=config.conversation_affinity_ttl,
            cooldown=config.account_cooldown,
            rotation_idle_seconds=config.account_rotation_idle_seconds,
            rotation_credit_share=config.account_rotation_credit_share,
            min_credits=config.min_account_credits,
            prefer_expiring=config.prefer_expiring_credits,
        )
    native_store = native_agent.NativeSessionStore(accounts.db)
    image_store = ImageHistoryStore(accounts.db)
    tool_result_store = ToolResultStore()

    async def _native_bill_fetch(
        token: str, session_id: str
    ) -> Optional[dict[str, Any]]:
        result = await activity.session_usage(config, token, session_id)
        if not result.get("ok"):
            return None
        data = result.get("data") or {}
        return {
            "input_tokens": int(data.get("input_tokens") or 0),
            "cached_tokens": int(data.get("cached_tokens") or 0),
            "credits": float(data.get("credits") or 0.0),
        }

    native_billing_tracker = native_billing.NativeBillingTracker(
        fetch=_native_bill_fetch,
        inject=lambda request_id, cached, credits, estimated=False: api_keys.attach_billing(
            request_id, cached_tokens=cached, credits=credits, estimated=estimated
        ),
        # 上游对超大会话不再给按轮增量时，按「模型倍率 × token」估算，日志里标 ≈
        estimate=lambda account_id, prompt, model, **extra: api_keys.estimate_credits(
            account_id,
            prompt,
            model=model,
            completion_tokens=int(extra.get("completion_tokens") or 0),
            cached_tokens=extra.get("cached_tokens") or None,
        ),
        # 窗口与轮询间隔跟随「通用 → 账单结算」的设置，改了立即生效
        timeout_provider=lambda: float(
            getattr(config, "billing_window_seconds", 60) or 60
        ),
        poll_interval_provider=lambda: float(
            getattr(config, "billing_scan_seconds", 5) or 5
        ),
    )

    def request_ip(request: Request) -> str:
        return client_ip(request, bool(config.trust_proxy))

    def authorize(request: Request) -> ApiAuth:
        supplied = ""
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            supplied = header[7:].strip()
        if not supplied:
            supplied = request.headers.get("x-api-key", "").strip()
        keys = [item.strip() for item in config.api_key.split(",") if item.strip()]
        if supplied and any(hmac.compare_digest(supplied, key) for key in keys):
            return ApiAuth(name="static", static=True)
        if supplied:
            record, error = api_keys.authorize(supplied, request_ip(request))
            if record is not None:
                return ApiAuth(
                    key_id=record.id,
                    name=record.name,
                    scopes=tuple(
                        item.strip()
                        for item in record.scopes.split(",")
                        if item.strip()
                    ),
                    allowed_accounts=tuple(
                        item.strip()
                        for item in record.allowed_accounts.split(",")
                        if item.strip()
                    ),
                    pool_id=record.pool_id,
                    static=False,
                )
            if "quota" in error:
                raise HTTPException(status_code=429, detail=error)
            if "ip not allowed" in error:
                raise HTTPException(status_code=403, detail=error)
            raise HTTPException(status_code=401, detail=error or "invalid api key")
        if config.api_key:
            raise HTTPException(status_code=401, detail="invalid api key")
        host = request_ip(request)
        if host in LOOPBACK_HOSTS or host.startswith("127."):
            return ApiAuth(name="local", static=True)
        raise HTTPException(
            status_code=403,
            detail="TRAE_MOUTH_API_KEY is not configured; remote access denied",
        )

    def allowed_scope(auth: ApiAuth) -> Optional[set[str]]:
        """这个 Key 能用的账号范围；None 表示不限。

        选了服务账号池就只认池里的账号。池是空的也算限定：严格 503，不回落
        到其他账号，否则两个池就没法互不影响。
        """
        if auth.pool_id:
            return accounts.pool_account_ids(auth.pool_id)
        return set(auth.allowed_accounts) or None

    def prepare_account(record: Any) -> tuple[Any, Any, Any]:
        secrets = accounts.get_secrets(record.id)
        now = int(time.time())
        expiry = secrets.token_expires_at
        if expiry and expiry <= now + 60 and secrets.refresh_token:
            if expiry <= now:
                refresher.refresh(record.id)
                record = accounts.get(record.id) or record
                secrets = accounts.get_secrets(record.id)
            else:
                # Keep the current valid token and refresh off the request path.
                threading.Thread(
                    target=refresher.refresh,
                    args=(record.id,),
                    name=f"account-refresh-{record.id}",
                    daemon=True,
                ).start()
        if not secrets.token:
            raise HTTPException(status_code=503, detail="account has no token")
        device = ensure_device(accounts, record.id, config)
        return record, secrets, device

    def _resolve(account_id: str, model: str, prefer_max: bool):
        # 目录是全局快照，只读不拉：刷新统一交给每天一次的轮询任务。
        catalog = model_catalog_for(account_id, False)
        resolved = ide_chat.resolve_model(
            catalog, model, prefer_max=prefer_max
        )
        if resolved is None:
            # 别名只做兜底：真实模型名优先，避免别名遮蔽目录里的同名模型。
            alias_target = features.resolve(model)
            if alias_target:
                resolved = ide_chat.resolve_model(
                    catalog, alias_target, prefer_max=prefer_max
                )
        return catalog, resolved

    async def _preflight(
        stream: AsyncIterator[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], bool]:
        timeout = max(10, int(getattr(config, "first_token_timeout", 120) or 120))
        return await _preflight_stream(stream, timeout)

    async def _with_heartbeat(
        stream: AsyncIterator[dict[str, Any]],
    ) -> AsyncIterator[dict[str, Any]]:
        interval = max(1, int(getattr(config, "stream_heartbeat", 15) or 15))
        iterator = stream.__aiter__()
        pending: Optional[asyncio.Task[dict[str, Any]]] = None
        try:
            while True:
                if pending is None:
                    pending = asyncio.create_task(iterator.__anext__())
                done, _ = await asyncio.wait({pending}, timeout=interval)
                if not done:
                    yield {"event": "__heartbeat__", "data": {}}
                    continue
                task, pending = pending, None
                try:
                    event = task.result()
                except StopAsyncIteration:
                    return
                yield event
        finally:
            # 客户端断连时把挂起的 __anext__ 收掉，并关闭上游流；
            # 否则协程与 httpx 连接会挂到 GC，取回时还会撞上
            # "asynchronous generator is already running"。
            if pending is not None and not pending.done():
                pending.cancel()
                try:
                    await pending
                except (asyncio.CancelledError, StopAsyncIteration):
                    pass
            closer = getattr(stream, "aclose", None)
            if closer is not None:
                try:
                    await closer()
                except RuntimeError:
                    pass

    @router.get("/v1/usage/{request_id}")
    async def get_usage(
        request_id: str,
        auth: ApiAuth = Depends(authorize),
    ) -> dict[str, Any]:
        """按请求号回查单条用量（网关扩展）。

        上游流式响应不带缓存命中数，真值由延迟账单回查异步补写；下游可以
        取响应头 X-Request-Id 后重试本接口，直到 billing_ok 为 true。
        """

        if not auth.allows("chat"):
            raise HTTPException(status_code=403, detail="api key scope denied")
        event = api_keys.event_by_request_id(
            request_id, api_key_id=auth.key_id
        )
        if event is None:
            raise HTTPException(status_code=404, detail="usage not found")
        return {
            "object": "usage.event",
            "request_id": str(event.get("request_id") or request_id),
            "model": str(event.get("model") or ""),
            "status": int(event.get("status") or 0),
            "created_at": int(event.get("created_at") or 0),
            "prompt_tokens": int(event.get("prompt_tokens") or 0),
            "completion_tokens": int(event.get("completion_tokens") or 0),
            "total_tokens": int(event.get("total_tokens") or 0),
            "cached_tokens": int(event.get("cached_tokens") or 0),
            "credits": round(float(event.get("credits") or 0), 4),
            "billing_ok": bool(event.get("billing_ok") or 0),
            # 本轮因输出额度耗尽丢弃了残缺的工具调用（行为不变，仅可观测）
            "truncated": bool(event.get("truncated") or 0),
            # 账单有延迟：pending 表示还在退避重查，不能当成"0 消耗"
            "billing_status": "settled" if event.get("billing_ok") else "pending",
        }

    @router.get("/v1/status")
    async def service_status() -> dict[str, Any]:
        """公开状态：只给版本与能力概况，不含账号统计、明细与密钥。"""

        now = int(time.time())
        native = bool(getattr(config, "native_tools", False))
        return {
            "ok": True,
            "version": version,
            "uptime_seconds": max(0, now - started_at) if started_at else 0,
            "mode": (
                "IDE / SOLO" if getattr(config, "global_ide", True) else "自适应"
            ),
            "native_tools": native,
            "tool_execution": "client",
            # 上游端点：只给域名与路径，不含任何令牌；便于核对当前指向
            "upstream": {
                "auth_host": str(getattr(config, "trae_auth_host", "")),
                "gateway": str(getattr(config, "model_gateway", "")),
                "web_api": str(getattr(config, "web_api_base", "")),
                "usage_api": str(getattr(config, "usage_api_host", "")),
                "channels": ["ide", "solo", "work", "remote"],
            },
            # 工具桥接能力：工具始终在调用方执行，服务端只做协议转换
            "tools": {
                "execution": "client",
                "native": native,
                "native_v5": bool(getattr(config, "native_v5", False)),
                "prompt_bridge": True,
                "parallel_calls": True,
                "protocols": [
                    "openai_chat",
                    "openai_responses",
                    "anthropic_messages",
                ],
            },
            "time": now,
        }

    # ---------- 会话控制面（显式会话 ID 或 X-Trae-Conversation-Id） ----------

    def _require_session_scope(auth: ApiAuth) -> None:
        if not auth.allows("chat"):
            raise HTTPException(status_code=403, detail="api key scope denied")

    def _session_key(session_id: str, auth: ApiAuth) -> str:
        external = _as_uuid(session_id)
        if not external:
            raise HTTPException(status_code=400, detail="session_id is required")
        scoped = _scoped_session_key(external, auth.key_id or auth.name)
        # 显式会话 ID 按 API Key 命名空间存储；同时兼容隐式会话响应头
        # 直接给出的 conversation_key。显式 ID 跨租户不会落到同一存储键。
        if scoped and native_store.list(scoped):
            return scoped
        if native_store.list(external):
            return external
        return scoped or external

    def _session_summary(session: native_agent.NativeSession) -> dict[str, Any]:
        pending_names = [
            str(item.get("name") or "")
            for item in session.pending
            if isinstance(item, Mapping)
        ]
        return {
            "branch_id": session.conversation_id,
            "protocol": session.protocol or "v3",
            "context_id": session.context_id,
            "user_message_id": session.user_message_id,
            "pending_count": len(session.pending),
            "pending_tools": pending_names,
            "history_id_count": len(session.history_ids),
            "history_count": len(session.histories),
            "after_compaction": bool(session.after_compaction),
            "account_id": session.account_id,
            "updated_at": int(session.updated_at or 0),
        }

    async def _request_json(request: Request) -> dict[str, Any]:
        # 直接读流而不是 request.body()：后者会把原始请求体缓存在请求对象上，
        # 直到整个请求结束才释放，而解析完成后原始字节就不再需要了。
        raw = b"".join([chunk async for chunk in request.stream()])
        if not raw or raw.isspace():
            return {}
        try:
            body = json.loads(raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid JSON body") from exc
        if not isinstance(body, Mapping):
            raise HTTPException(status_code=400, detail="invalid JSON body")
        return dict(body)

    async def _session_account(
        session: native_agent.NativeSession,
    ) -> tuple[Any, Any, Any]:
        if not session.account_id:
            raise HTTPException(status_code=409, detail="session has no account")
        record = accounts.get(session.account_id)
        if record is None:
            raise HTTPException(status_code=404, detail="session account not found")
        record, secrets, device = await asyncio.to_thread(
            prepare_account, record
        )
        return record, secrets, device

    def _pick_sessions(
        session_id: str, branch_id: str, auth: ApiAuth
    ) -> tuple[list[native_agent.NativeSession], list[native_agent.NativeSession]]:
        key = _session_key(session_id, auth)
        sessions = native_store.list(key)
        if branch_id:
            sessions = [
                item
                for item in sessions
                if str(item.conversation_id) == branch_id
            ]
        if not sessions:
            raise HTTPException(status_code=404, detail="session not found")
        return key, sessions

    @router.get("/v1/sessions/{session_id}")
    async def get_session(
        session_id: str,
        auth: ApiAuth = Depends(authorize),
    ) -> dict[str, Any]:
        """查看某个下游会话保存的原生分支状态。"""

        _require_session_scope(auth)
        key, sessions = _pick_sessions(session_id, "", auth)
        return {
            "object": "trae.session",
            "session_id": session_id,
            "conversation_key": key,
            "sessions": [_session_summary(item) for item in sessions],
        }

    @router.delete("/v1/sessions/{session_id}")
    async def delete_session(
        session_id: str,
        auth: ApiAuth = Depends(authorize),
    ) -> dict[str, Any]:
        """清空会话的原生任务与历史图片引用（幂等）。"""

        _require_session_scope(auth)
        key = _session_key(session_id, auth)
        sessions = native_store.list(key)
        native_store.clear(key)
        image_store.clear(key)
        return {
            "object": "trae.session.deleted",
            "session_id": session_id,
            "deleted": len(sessions),
        }

    @router.post("/v1/sessions/{session_id}/stop")
    async def stop_session(
        session_id: str,
        request: Request,
        auth: ApiAuth = Depends(authorize),
    ) -> dict[str, Any]:
        """对会话的 V5 上下文发送 stop(cancel/finish)。"""

        _require_session_scope(auth)
        body = await _request_json(request)
        action = str(body.get("action") or "cancel").strip().lower()
        if action not in {"cancel", "finish"}:
            raise HTTPException(
                status_code=400, detail="action must be cancel or finish"
            )
        branch_id = str(body.get("branch_id") or "").strip()
        _key, sessions = _pick_sessions(session_id, branch_id, auth)
        results: list[dict[str, Any]] = []
        for session in sessions:
            entry: dict[str, Any] = {
                "branch_id": session.conversation_id,
                "protocol": session.protocol or "v3",
                "context_id": session.context_id,
                "action": action,
                "ok": False,
            }
            if session.protocol != "v5" or not session.context_id:
                entry["error"] = "session has no v5 context"
                results.append(entry)
                continue
            try:
                record, secrets, device = await _session_account(session)
                entry["ok"] = bool(
                    await native_v5.stop_v5(
                        config,
                        secrets.token,
                        record.user_id,
                        device,
                        session.context_id,
                        action,
                    )
                )
            except HTTPException as exc:
                entry["error"] = str(exc.detail)
            except UpstreamError as exc:
                entry["error"] = str(exc)
            results.append(entry)
        return {
            "object": "trae.session.stop",
            "session_id": session_id,
            "action": action,
            "results": results,
        }

    @router.post("/v1/sessions/{session_id}/compact")
    async def compact_session(
        session_id: str,
        request: Request,
        auth: ApiAuth = Depends(authorize),
    ) -> dict[str, Any]:
        """手动压缩会话的 V5 上下文，并保存返回的摘要历史更新。"""

        _require_session_scope(auth)
        body = await _request_json(request)
        branch_id = str(body.get("branch_id") or "").strip()
        prompt = str(
            body.get("prompt")
            or "请压缩以上历史，保留关键信息与当前任务上下文。"
        )
        _key, sessions = _pick_sessions(session_id, branch_id, auth)
        session = next(
            (
                item
                for item in sessions
                if item.protocol == "v5"
                and item.context_id
                and item.history_ids
            ),
            None,
        )
        if session is None:
            raise HTTPException(
                status_code=409, detail="session has no v5 context to compact"
            )
        compact_turn = native_agent.NativeTurn(
            conversation_id=session.conversation_id,
            session_id=session.conversation_id,
            agent_run_id=session.agent_run_id,
            request_seq=session.request_seq,
            protocol="v5",
            context_id=session.context_id,
            user_message_id="m_" + uuid.uuid4().hex[:16],
            history_ids=list(session.history_ids),
            histories=list(session.histories),
            after_compaction=True,
        )
        compact_body = {
            "context_id": session.context_id,
            "history_id_list": list(session.history_ids),
            "turn": native_v5._turn_payload(compact_turn),
            "prompt_source": {
                "history_id_list": list(session.history_ids),
                "input": {
                    "user_message": {
                        "messages": [
                            {"type": "text", "text_content": prompt}
                        ]
                    }
                },
                "intent_result": {},
            },
        }
        try:
            record, secrets, device = await _session_account(session)
            updates = await native_v5.compact_v5(
                config,
                secrets.token,
                record.user_id,
                device,
                compact_body,
            )
        except native_agent.NativeUnavailable as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except UpstreamError as exc:
            raise HTTPException(
                status_code=getattr(exc, "status_code", 502) or 502,
                detail=str(exc),
            ) from exc
        update_map = {
            str(item.get("history_id") or ""): item
            for item in updates
            if isinstance(item, Mapping)
        }
        new_histories: list[dict[str, Any]] = []
        for item in session.histories:
            if not isinstance(item, Mapping):
                continue
            entry = dict(item)
            update = update_map.get(str(entry.get("history_id") or ""))
            if update is not None:
                entry["summary"] = str(update.get("summary") or "")
                entry["token_usage"] = int(update.get("token_usage") or 0)
            new_histories.append(entry)
        native_store.save(
            replace(
                session,
                histories=new_histories,
                after_compaction=True,
            )
        )
        return {
            "object": "trae.session.compact",
            "session_id": session_id,
            "branch_id": session.conversation_id,
            "context_id": session.context_id,
            "history_ids": list(session.history_ids),
            "updated": [
                {
                    "history_id": str(item.get("history_id") or ""),
                    "token_usage": int(item.get("token_usage") or 0),
                    "summary": str(item.get("summary") or ""),
                }
                for item in updates
                if isinstance(item, Mapping)
            ],
            "after_compaction": True,
        }

    @router.get("/v1/models")
    async def list_models(
        request: Request,
        account_id: str = "",
        auth: ApiAuth = Depends(authorize),
    ) -> dict[str, Any]:
        if not auth.allows("models"):
            raise HTTPException(status_code=403, detail="api key scope denied")
        # Key 级账号绑定：只列绑定账号的目录，避免列出这个 Key 调不通的模型
        allowed = allowed_scope(auth)
        if account_id:
            if allowed is not None and account_id not in allowed:
                raise HTTPException(
                    status_code=403,
                    detail="account not allowed for this api key",
                )
            record = accounts.get(account_id)
            if record is None:
                raise HTTPException(status_code=404, detail="account not found")
            records = [record]
        else:
            records = account_router.active(allowed)
            if not records:
                detail = (
                    "no allowed account for this api key"
                    if allowed is not None
                    else "no active account"
                )
                raise HTTPException(status_code=503, detail=detail)
        # 每个通道一份独立 ID（ide- / solo- / work- …），同一个模型在多个
        # 通道里各占一条，客户端按前缀就知道会走哪条链路。
        models: dict[str, dict[str, Any]] = {}
        fetched_at: Any = None
        group_order: list[str] = []
        if getattr(config, "models_list_ide", True):
            group_order.append("ide")
        if getattr(config, "models_list_solo", True):
            group_order.append("solo")
        # Web 通道只在关闭全局 IDE 时可用；它们的模型与 ide/solo 重叠，
        # 而且不支持工具和图片，不参与列表开关。
        if not getattr(config, "global_ide", True):
            for channel in ("remote", "work"):
                if getattr(config, f"models_list_{channel}", True):
                    group_order.append(channel)

        def absorb(catalog: dict[str, Any]) -> None:
            nonlocal fetched_at
            fetched_at = fetched_at or catalog.get("fetched_at")
            groups = catalog.get("groups") or {}
            for group_key in group_order:
                group = groups.get(group_key)
                if not isinstance(group, Mapping):
                    continue
                web = group_key in web_chat.WEB_CHANNELS
                for model in group.get("models") or []:
                    config_name = str(model.get("config_name") or "")
                    if not config_name:
                        continue
                    model_id = f"{group_key}-{config_name}"
                    item = models.setdefault(
                        model_id,
                        {
                            "model": model,
                            "tools": not web,
                            "endpoints": [],
                        },
                    )
                    if group_key not in item["endpoints"]:
                        item["endpoints"].append(group_key)

        # 目录是全局快照，与账号无关；这里只读，不触发刷新
        catalog: Any = None
        try:
            catalog = model_catalog_for("", False)
        except Exception:
            catalog = None
        if isinstance(catalog, dict):
            absorb(catalog)
        else:
            # 一份快照都没有（通常是刚部署）：同步拉一次，保证列表不为空
            try:
                absorb(model_catalog_for(records[0].id, True))
            except Exception:
                pass
        data = [
            model_catalog.to_openai_model(
                item["model"],
                model_id,
                tools=item["tools"],
                ranks=_REASONING_RANKS,
                created=fetched_at,
                endpoints=item["endpoints"],
            )
            for model_id, item in models.items()
        ]
        return {"object": "list", "data": sorted(data, key=lambda item: item["id"])}

    def record_usage(
        *,
        request_id: str,
        auth: ApiAuth,
        account_id: str,
        model: str,
        status: int,
        usage: Any,
        first_token_ms: int,
        started: float,
        error: str = "",
        source_ip: str = "",
        client: str = "",
        reasoning_effort: str = "",
        context_window: int = 0,
        conversation_key: str = "",
        endpoint: str = "/v1/chat/completions",
        tools_used: bool = False,
        tool_calls: int = 0,
        transport: str = "",
        truncated: bool = False,
    ) -> None:
        payload = usage if isinstance(usage, Mapping) else {}
        prompt_tokens = int(payload.get("prompt_tokens") or 0)
        # 下一轮起用这条会话真实的字符/token 比例算历史预算；只认整段重放
        last_render = _LAST_RENDER.pop(request_id, None)
        if last_render is not None and last_render[1] == "replay":
            remember_history_ratio(conversation_key, last_render[0], prompt_tokens)
        completion_tokens = int(payload.get("completion_tokens") or 0)
        total_tokens = int(
            payload.get("total_tokens") or prompt_tokens + completion_tokens
        )
        cached_tokens = 0
        details = payload.get("prompt_tokens_details")
        if isinstance(details, Mapping):
            cached_tokens = int(details.get("cached_tokens") or 0)
        if prompt_tokens > 0:
            cached_tokens = min(max(cached_tokens, 0), prompt_tokens)
        latency_ms = int((time.time() - started) * 1000)
        try:
            api_keys.add_event(
                request_id=request_id,
                api_key_id=auth.key_id,
                account_id=account_id,
                model=model,
                endpoint=endpoint,
                status=status,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                cached_tokens=cached_tokens,
                first_token_ms=first_token_ms,
                latency_ms=latency_ms,
                error=error,
                source_ip=source_ip,
                client=client,
                reasoning_effort=reasoning_effort,
                context_window=context_window,
                conversation_key=conversation_key,
                tools_used=tools_used,
                tool_calls=tool_calls,
                transport=transport,
                truncated=truncated,
            )
            api_keys.record_usage(
                auth.key_id,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
            )
        except Exception:
            logger.exception("failed to record api usage")

    def _billing_weight(turn: Any) -> float:
        """积分分摊的权重，由各轮累计的 token 折算；拿不到时返回 0，结算退回按输入平均分。"""

        prompt = max(0, int(getattr(turn, "billed_prompt_tokens", 0) or 0))
        if prompt <= 0:
            return 0.0
        return api_keys.cost_weight(
            prompt,
            int(getattr(turn, "billed_cached_tokens", 0) or 0),
            int(getattr(turn, "billed_completion_tokens", 0) or 0),
        )

    async def _lookup_billing(
        token: str,
        session_id: str,
        request_id: str,
        prompt_tokens: int = 0,
        account_id: str = "",
        completion_tokens: int = 0,
        attempts: int = 4,
    ) -> None:
        """延迟回查真实账单，结算延迟时退避重试。

        流式事件里的缓存计数恒为 0（上游不报），只有账单接口有真实值。
        账单按会话累计，且结算有延迟，所以必须核对增量：只有这次新增的输入
        与本次请求的 prompt 对得上才采信，否则宁可不记也不写错数。

        账单还没结算到本轮时退避后再查；多次都拿不到就保持 billing_ok=0，
        下游把这条记录当成"结算中"，不会把未知的缓存与积分伪装成 0。
        """

        # 总窗口与轮询间隔都跟随设置：每 N 秒查一次上游，窗口内没到账就估算
        window = max(1.0, float(getattr(config, "billing_window_seconds", 60) or 60))
        interval = max(1.0, float(getattr(config, "billing_scan_seconds", 5) or 5))
        started = time.monotonic()
        while True:
            remaining = window - (time.monotonic() - started)
            if remaining <= 0:
                break
            try:
                await asyncio.sleep(min(interval, remaining))
                result = await activity.session_usage(config, token, session_id)
                if not result.get("ok"):
                    continue
                data = result.get("data") or {}
                delta = api_keys.settle_billing(
                    session_id,
                    input_tokens=int(data.get("input_tokens") or 0),
                    output_tokens=int(data.get("output_tokens") or 0),
                    cached_tokens=int(data.get("cached_tokens") or 0),
                    credits=float(data.get("credits") or 0.0),
                )
                added_input = int(delta.get("input_tokens") or 0)
                if prompt_tokens > 0 and added_input <= 0:
                    # 账单还没结算到这一轮，留待下次轮询重查
                    continue
                if prompt_tokens > 0:
                    # 增量与本轮 prompt 差太远，说明账上混进了别的请求
                    if abs(added_input - prompt_tokens) > max(256, prompt_tokens // 5):
                        logger.debug(
                            "billing delta mismatch: bill=%d prompt=%d",
                            added_input,
                            prompt_tokens,
                        )
                        return
                cached = int(delta.get("cached_tokens") or 0)
                if prompt_tokens > 0:
                    # 缓存命中不可能超过输入本身
                    cached = min(cached, prompt_tokens)
                api_keys.attach_billing(
                    request_id,
                    cached_tokens=cached,
                    credits=float(delta.get("credits") or 0.0),
                )
                return
            except Exception:
                logger.debug("billing lookup failed", exc_info=True)
        # 窗口内一直没拿到账单：按账号最近单价估算，避免文本通道留空
        if prompt_tokens > 0 and account_id:
            # 估算要计入输出：输出多的请求实际更贵
            cached, credits = api_keys.estimate_credits(
                account_id, prompt_tokens, completion_tokens=completion_tokens
            )
            if credits > 0:
                api_keys.attach_billing(
                    request_id,
                    cached_tokens=min(cached, prompt_tokens),
                    credits=credits,
                    estimated=True,
                )

    def _schedule_billing(
        token: str,
        session_id: str,
        request_id: str,
        prompt_tokens: int = 0,
        account_id: str = "",
        completion_tokens: int = 0,
    ) -> None:
        """后台补查账单；只在有会话 id 的成功请求上做。"""

        if not session_id or not token:
            return
        try:
            asyncio.get_running_loop().create_task(
                _lookup_billing(
                    token, session_id, request_id, prompt_tokens, account_id, completion_tokens
                )
            )
        except RuntimeError:
            pass

    def _has_images(messages: Any) -> bool:
        for message in messages or []:
            if not isinstance(message, Mapping):
                continue
            content = message.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if isinstance(part, Mapping) and str(
                    part.get("type") or ""
                ).lower() in {"image_url", "image", "input_image"}:
                    return True
        return False

    def _image_media_type(url: Any) -> str:
        parsed = ide_upload.parse_data_url(url)
        return parsed[0] if parsed else "image/png"

    def _native_enabled(payload: ChatRequest, web: bool) -> bool:
        # 图片由 _open_native 先上传换取引用编号；上传失败会抛
        # NativeUnavailable 自动退回 IDE 通道。没有工具但带图片时也走原生，
        # 这样历史图片可以用 view_image 回灌。
        return (
            bool(getattr(config, "native_tools", False))
            and not web
            and (bool(payload.tools) or _has_images(payload.messages))
            and payload.tool_choice != "none"
        )

    def native_unsupported(account_id: str, model: str) -> bool:
        """这个账号与模型最近是否被判过「原生确定性不可用」。"""

        key = (account_id, model)
        until = NATIVE_UNSUPPORTED.get(key)
        if until is None:
            return False
        if until <= time.time():
            NATIVE_UNSUPPORTED.pop(key, None)
            return False
        return True

    def note_native_unsupported(account_id: str, model: str) -> None:
        NATIVE_UNSUPPORTED[(account_id, model)] = (
            time.time() + NATIVE_UNSUPPORTED_TTL
        )

    async def _open_native(
        record: Any,
        secrets: Any,
        device: Any,
        resolved: Mapping[str, Any],
        payload: ChatRequest,
        conversation_key: str,
        image_key: str,
        effective_effort: str,
        request_id: str,
        *,
        protocol: str = "v3",
        retry_note: str = "",
        conversation_family: str = "",
        rebuild: bool = False,
    ) -> tuple[AsyncIterator[dict[str, Any]], Any]:
        """打开原生工具通道；不可用时抛 NativeUnavailable 交给文本通道。

        ``retry_note`` 是同一请求内重建时追加到提示词末尾的提醒，首轮为空。
        ``conversation_family`` 是这段对话与模型无关的族号，切换模型后靠它找到
        旧模型的会话。``rebuild`` 表示这是同一请求内的重建：上一轮已经向上游发过
        这次请求的内容，重建按老办法整段重放。
        """

        use_v5 = protocol == "v5"
        # 闲置超过这个时长就不再续接：客户端换新任务时可能撞上同一个会话键
        # （第一句相同），接上去会带着旧任务的上下文回答。
        history_ttl = int(getattr(config, "native_history_ttl", 0) or 0)
        history_images = image_store.list(
            image_key,
            ttl=int(getattr(config, "image_history_ttl", 0) or 0),
        )
        turn: Any = None

        def reset_native_state(conversation: str = "") -> None:
            # 任务没建成或整体失败：只丢这条上游会话的状态，其它并行分支保留
            native_store.clear(conversation_key, conversation)

        # 回灌/重放带工具结果的轮次时不再强制调用工具，和主链路的
        # effective_tool_choice 保持一致。
        native_choice = payload.tool_choice
        if any(
            isinstance(message, Mapping)
            and str(message.get("role") or "").lower() == "tool"
            for message in payload.messages
        ):
            native_choice = None
        entries, back_map = _native_tools_for_request(
            payload.tools,
            native_choice,
            use_v5,
            _has_images(payload.messages) or bool(history_images),
        )
        if not entries:
            raise native_agent.NativeUnavailable("no usable tool definitions")
        # 原生通道原样发送完整 schema（不压缩），记体积便于判断请求体为什么大。
        logger.info(
            "native tools: count=%d schema_chars=%d",
            len(entries),
            sum(
                len(json.dumps(entry.get("input_schema") or "", ensure_ascii=False))
                for entry in entries
            ),
        )
        # 上游自带内置 Task 子代理，模型会优先用它；提前认出客户端声明的
        # 子代理工具，好把内置调用接过来（提示词里也会点名它）。
        subagent = native_agent.subagent_target(payload.tools, back_map)
        # 同一个 key 下可能有并行分支各自留着原生任务；优先选与本次工具结果
        # 匹配得最多的那一条，匹配不上再退回最近使用的一条（用于识别追加提问）。
        # 闲置超过 ttl 的任务不再参与：它可能属于另一个会话（第一句相同）。
        model_key = _model_key(payload.model)
        stored = [
            item
            for item in native_store.list(conversation_key)
            if native_agent.state_is_fresh(item, history_ttl)
            and (str(getattr(item, "protocol", "v3") or "v3") == protocol)
        ]
        # 模型不同的旧上下文不能续接：上下文建立时模型就固定了，续上去用的
        # 仍是旧模型。这类会话只作为「带着历史新建上下文」的来源。
        sessions = [
            item
            for item in stored
            if not getattr(item, "model", "") or item.model == model_key
        ]
        session = sessions[0] if sessions else None
        matched, contents = [], {}
        for candidate in sessions:
            hit, hit_contents = native_agent.pending_for_messages(
                candidate, payload.messages
            )
            if hit and len(hit) > len(matched):
                session, matched, contents = candidate, hit, hit_contents
        # 诊断：记下这一轮为什么没走续接。只用于日志，不改变判定。
        replay_reason = ""
        # V5：工具结果之后追加的用户消息可以和工具结果放进同一次续接，原上下文
        # 照常沿用，模型也就不必面对一段压成文字的重放。重建那一轮、追加的内容
        # 不只是用户消息、消息里带图片、或者工具结果没有全部回来时，仍然放弃原
        # 上下文，由后面按「带着历史新建上下文」或整段重放处理。
        followup_tail: list[Any] = []
        if session is not None and native_agent.has_followup_instruction(
            session, payload.messages
        ):
            if (
                use_v5
                and not rebuild
                and len(matched) == len(session.pending)
                and record.id == session.account_id
                and session.context_id
                and session.history_ids
                and getattr(config, "native_v5_followup_continue", True)
            ):
                followup_tail = native_agent.followup_user_messages(
                    session, payload.messages
                )
                if ide_chat.collect_image_urls(followup_tail):
                    followup_tail = []
            if followup_tail:
                logger.info(
                    "native v5 continue with follow-up: messages=%d",
                    len(followup_tail),
                )
            else:
                # V3 的续接只能回灌工具结果，接不住同一请求里追加的用户指令或
                # 图片：这个任务不能续，整段历史重开一个原生任务。
                replay_reason = "followup_instruction"
                native_store.clear(conversation_key, session.conversation_id)
                session = None
                matched, contents = [], {}
        # 没命中任何待回灌调用时 session 只是「最近更新的那条」，可能是
        # 同键下另一条会话的任务；此时不能否决也不能清掉它。
        if (
            session is not None
            and matched
            and native_agent.builtin_subagent_pending(session.pending)
        ):
            # 内置 Task 是上游的服务端子代理：commit 它的结果会让上游另起一个
            # 子代理（subagent_create，描述为空），父任务收不到结果。这类轮次
            # 放弃续接，按整段历史重建，工具结果作为已执行记录回放。
            replay_reason = "builtin_subagent"
            native_store.clear(conversation_key, session.conversation_id)
            session = None
            matched, contents = [], {}
        # 客户端常把图片和问题拆成两条用户消息：取最近一条带图片的用户消息
        # 作为本轮附件；只认最后一条会把图丢掉。
        image_index, image_content = native_agent.last_user_image(payload.messages)
        # 上传失败按「原生通道重试次数」重试：单张图抖动不该丢掉整个通道。
        # 重试次数为 0 时只试一次。
        upload_retries = native_agent.retry_count(config)

        async def upload_image_id(url: str) -> str:
            for attempt in range(upload_retries + 1):
                image_id = await ide_upload.upload_image(
                    config,
                    secrets.token,
                    record.user_id,
                    device,
                    url,
                    account_id=record.id,
                    transport=transport,
                    client=async_client,
                )
                if image_id:
                    return image_id
                if attempt >= upload_retries:
                    break
                delay = min(2.0, 0.5 * (attempt + 1))
                logger.info(
                    "native image upload failed (%d/%d); retrying in %ss account=%s",
                    attempt + 1,
                    upload_retries,
                    delay,
                    record.id,
                )
                await asyncio.sleep(delay)
            return ""

        def v5_auto_tool(
            item: Mapping[str, Any], arguments: str
        ) -> Optional[dict[str, Any]]:
            """V5 网关内部工具代答：历史图片 view_image。"""

            if str(item.get("name") or "") != native_agent.VIEW_IMAGE_NAME:
                return None
            call_id = str(item.get("id") or "")
            v5_name = str(item.get("v5_name") or native_v5.DEFER_TOOL)
            index = 0
            try:
                args = json.loads(arguments or "{}")
                if isinstance(args, Mapping):
                    index = int(args.get("index") or 0)
            except (ValueError, TypeError):
                index = 0
            ref = image_store.get(image_key, index)
            if ref:
                result = native_v5.tool_result_entry(
                    call_id,
                    v5_name,
                    f"已查看历史图片 #{index}",
                )
                result["images"] = [
                    {
                        "url": ref["image_id"],
                        "media_type": ref["media_type"],
                    }
                ]
                return result
            return native_v5.tool_result_entry(
                call_id,
                v5_name,
                f"没有找到历史图片 #{index}",
                is_error=True,
            )

        if (
            use_v5
            and session is not None
            and not matched
            and not _v5_history_matches_payload(session, payload.messages)
        ):
            # 同键下可能有并行分支；找历史签名对得上的那条复用上下文。
            for candidate in sessions:
                if candidate is session:
                    continue
                if (
                    candidate.account_id == record.id
                    and candidate.context_id
                    and candidate.history_ids
                    and _v5_history_matches_payload(
                        candidate, payload.messages
                    )
                ):
                    session = candidate
                    break
        continuation = bool(
            session and matched and record.id == session.account_id
        )
        resume_v5 = bool(
            use_v5
            and session is not None
            and not matched
            and record.id == session.account_id
            and session.context_id
            and session.history_ids
            and _v5_history_matches_payload(session, payload.messages)
        )
        carry: Optional[tuple[Any, list[Any]]] = None
        if (
            use_v5
            and not continuation
            and not resume_v5
            and not rebuild
            and replay_reason != "builtin_subagent"
            and getattr(config, "native_v5_carry_history", True)
        ):
            # 不得不新建上下文（切换模型、换账号、待回灌的调用对不上等）：把这段
            # 对话已有的历史按结构带进新上下文，模型看到的是真实形态的工具调用，
            # 不必面对一段压成文字的重放。来源是这段对话最近用过的会话，包含切换
            # 模型之前的；它的最后一轮必须能在这次请求的消息里对上。
            sources = list(stored)
            seen = {(item.conversation_key, item.conversation_id) for item in sources}
            if conversation_family:
                try:
                    siblings = native_store.list_family(conversation_family)
                except Exception:  # noqa: BLE001
                    siblings = []
                for item in siblings:
                    if (item.conversation_key, item.conversation_id) in seen:
                        continue
                    if (
                        str(getattr(item, "protocol", "v3") or "v3") != protocol
                        or not native_agent.state_is_fresh(item, history_ttl)
                    ):
                        continue
                    seen.add((item.conversation_key, item.conversation_id))
                    sources.append(item)
            sources.sort(
                key=lambda item: int(getattr(item, "updated_at", 0) or 0),
                reverse=True,
            )
            carry = _v5_carry_plan(sources, payload.messages)
            if carry is not None and not carry[1]:
                carry = None
        if resume_v5:
            # 新用户轮复用已有 V5 context：只发本轮用户输入，旧历史由
            # history_id_list 指定，避免每轮整段重放。
            last_assistant = -1
            for index, message in enumerate(payload.messages):
                if (
                    isinstance(message, Mapping)
                    and str(message.get("role") or "").lower()
                    == "assistant"
                ):
                    last_assistant = index
            tail_start = last_assistant + 1
            tail = [
                message
                for message in payload.messages[tail_start:]
                if isinstance(message, Mapping)
                and str(message.get("role") or "").lower() == "user"
            ]
            if not tail:
                tail = [
                    message
                    for message in payload.messages
                    if isinstance(message, Mapping)
                    and str(message.get("role") or "").lower() == "user"
                ][-1:]
            rel_image_index = (
                image_index - tail_start if image_index >= tail_start else -1
            )
            resume_prompt = native_agent.render_messages(
                tail,
                0,
                image_refs=history_images,
                attached_image_index=rel_image_index,
            )
            urls = (
                list(
                    dict.fromkeys(
                        ide_chat.collect_image_urls(
                            [{"role": "user", "content": image_content}]
                        )
                    )
                )
                if image_content
                else []
            )
            uploaded = (
                await asyncio.gather(
                    *(upload_image_id(url) for url in urls),
                    return_exceptions=True,
                )
                if urls
                else []
            )
            image_ids: list[str] = []
            uploaded_images: list[tuple[str, str]] = []
            for url, image_id in zip(urls, uploaded):
                if not isinstance(image_id, str) or not image_id:
                    continue
                image_ids.append(image_id)
                uploaded_images.append((image_id, _image_media_type(url)))
            if urls and not image_ids:
                raise native_agent.NativeUnavailable("image upload failed")
            if uploaded_images:
                image_store.append(image_key, uploaded_images)
            resume_prompt += native_agent.prompt_rules(
                native_choice, payload.parallel_tool_calls, entries
            )
            user_message_id = "m_" + uuid.uuid4().hex[:16]
            agent_run_id = session.agent_run_id or (
                "r_" + uuid.uuid4().hex[:16]
            )
            resume_turn = native_agent.NativeTurn(
                conversation_id=session.conversation_id,
                session_id=session.conversation_id,
                agent_run_id=agent_run_id,
                request_seq=1,
                protocol="v5",
                context_id=session.context_id,
                user_message_id=user_message_id,
                history_ids=list(session.history_ids),
                histories=list(session.histories),
                after_compaction=session.after_compaction,
            )
            body = native_v5.build_resume_body(
                resume_turn,
                prompt=resume_prompt,
                image_ids=image_ids,
                effort=effective_effort,
                histories=(
                    list(session.histories) if session.histories else None
                ),
                entries=entries,
                # 开了跳过压缩时每个请求都带标记；会话本身带标记的照旧带上
                after_compaction=native_v5.skip_compaction(config)
                or bool(session.after_compaction),
            )
            path = native_v5.GENERATE_PATH
            turn_args = dict(
                conversation_id=session.conversation_id,
                session_id=session.conversation_id,
                agent_run_id=agent_run_id,
                request_seq=1,
                protocol="v5",
                context_id=session.context_id,
                user_message_id=user_message_id,
                history_ids=list(session.history_ids),
                histories=list(session.histories),
                after_compaction=session.after_compaction,
            )
            conversation_id = session.conversation_id
            logger.info(
                "native v5 resume: histories=%d prompt_chars=%d images=%d after_compaction=%s",
                len(turn_args["history_ids"]),
                len(resume_prompt),
                len(image_ids),
                bool(body.get("after_compaction")),
            )
        elif continuation and use_v5:
            # V5 续接：把客户端工具结果转成 ToolResult 列表（含工具结果图片），
            # 用 context_id + history_id_list 继续同一上下文。上一轮同轮已
            # 代答/执行的工具结果也要一并回灌。
            results: list[dict[str, Any]] = [
                dict(item)
                for item in (session.auto_results or [])
                if isinstance(item, Mapping)
            ]
            for item in matched:
                call_id = str(item.get("id") or "")
                v5_name = str(item.get("v5_name") or native_v5.DEFER_TOOL)
                content = contents.get(call_id, "")
                result = native_v5.tool_result_entry(
                    call_id, v5_name, content
                )
                urls = list(
                    dict.fromkeys(
                        ide_chat.collect_image_urls(
                            [{"role": "user", "content": content}]
                        )
                    )
                )
                if urls:
                    uploaded_pairs = await asyncio.gather(
                        *(upload_image_id(url) for url in urls),
                        return_exceptions=True,
                    )
                    images: list[dict[str, str]] = []
                    for url, image_id in zip(urls, uploaded_pairs):
                        if isinstance(image_id, str) and image_id:
                            images.append(
                                {
                                    "url": image_id,
                                    "media_type": _image_media_type(url),
                                }
                            )
                    if images:
                        result["images"] = images
                results.append(result)
            v5_turn = native_agent.NativeTurn(
                conversation_id=session.conversation_id,
                session_id=session.conversation_id,
                agent_run_id=session.agent_run_id,
                request_seq=1,
                protocol="v5",
                context_id=session.context_id,
                user_message_id=session.user_message_id,
                history_ids=list(session.history_ids),
                histories=list(session.histories),
                after_compaction=session.after_compaction,
            )
            # 工具结果之后还有新的用户消息：和工具结果放进同一次续接，原上下文
            # 继续沿用；整段重放时模型容易只回一句说明就停下。
            input_extra: Optional[dict[str, Any]] = None
            if followup_tail:
                followup_prompt = native_agent.render_messages(
                    followup_tail,
                    0,
                    image_refs=history_images,
                    attached_image_index=native_agent.last_user_image(followup_tail)[0],
                )
                if followup_prompt.strip():
                    input_extra = {
                        "user_message": {
                            "messages": [
                                {"type": "text", "text_content": followup_prompt}
                            ]
                        }
                    }
            body = native_v5.build_continue_body(
                v5_turn,
                results,
                input_extra=input_extra,
                # 开了跳过压缩时每个请求都带标记；会话本身带标记的照旧带上
                after_compaction=native_v5.skip_compaction(config)
                or bool(session.after_compaction),
            )
            path = native_v5.GENERATE_PATH
            turn_args = dict(
                conversation_id=session.conversation_id,
                session_id=session.conversation_id,
                agent_run_id=session.agent_run_id,
                request_seq=1,
                protocol="v5",
                context_id=session.context_id,
                user_message_id=session.user_message_id,
                history_ids=list(session.history_ids),
                histories=list(session.histories),
                after_compaction=session.after_compaction,
            )
            logger.info(
                "native v5 continue: results=%d history=%d followup=%d after_compaction=%s",
                len(results),
                len(turn_args["history_ids"]),
                len(followup_tail),
                bool(body.get("after_compaction")),
            )
        elif continuation:
            # 诊断：上游续接通道实测只保留工具结果的前约 2 万字符，记下每次的体积。只用于日志。
            _sizes = sorted(
                (len(value) if isinstance(value, str) else len(str(value)) for value in contents.values()),
                reverse=True,
            )
            # 大工具结果完整内容留在网关内存，供 read_tool_result 分段读取。
            for item in matched:
                call_id = str(item.get("id") or "")
                raw = native_agent._text_of(contents.get(call_id, ""))
                if (
                    len(raw.encode("utf-8"))
                    > native_agent.TOOL_RESULT_LIMIT_BYTES
                ):
                    tool_result_store.put(call_id, raw)
            logger.info(
                "native commit: results=%d max_chars=%d over20k=%d",
                len(contents),
                _sizes[0] if _sizes else 0,
                sum(1 for size in _sizes if size > 20000),
            )
            # 工具结果里的图片：上传后随 commit 回灌。失败只跳过该张，
            # 文字结果照常提交。
            tool_images: dict[str, list[dict[str, Any]]] = {}
            pairs = [
                (str(item.get("id") or ""), url)
                for item in matched
                for url in dict.fromkeys(
                    ide_chat.collect_image_urls(
                        [
                            {
                                "role": "user",
                                "content": contents.get(str(item.get("id") or "")),
                            }
                        ]
                    )
                )
            ]
            if pairs:
                uploaded_pairs = await asyncio.gather(
                    *(upload_image_id(url) for _, url in pairs),
                    return_exceptions=True,
                )
                for (call_id, url), image_id in zip(pairs, uploaded_pairs):
                    if not isinstance(image_id, str) or not image_id:
                        continue
                    tool_images.setdefault(call_id, []).append(
                        {"url": image_id, "media_type": _image_media_type(url)}
                    )
            body = native_agent.build_commit_body(
                conversation_id=session.conversation_id,
                task_id=session.task_id,
                request_seq=session.request_seq + 1,
                pending=matched,
                contents=contents,
                user_id=record.user_id,
                device_id=device.device_id,
                images=tool_images or None,
            )
            path = native_agent.COMMIT_PATH
            turn_args = dict(
                conversation_id=session.conversation_id,
                session_id=session.conversation_id,
                task_id=session.task_id,
                agent_run_id=session.agent_run_id,
                request_seq=session.request_seq + 1,
            )
        else:
            conversation_id = uuid.uuid4().hex[:24]
            session_id = ""
            # 带着历史新建上下文时，只渲染来源最后一轮之后的新内容
            replay_messages: Any = carry[1] if carry is not None else payload.messages
            if carry is not None:
                image_content = native_agent.last_user_image(replay_messages)[1]
            # 只上传最近一条带图片的用户消息：更早的图片已在正文留引用，
            # 重复上传会让模型把它们都当成本轮附件。
            urls = (
                list(
                    dict.fromkeys(
                        ide_chat.collect_image_urls(
                            [{"role": "user", "content": image_content}]
                        )
                    )
                )
                if image_content
                else []
            )
            # 每张图要三次上游往返，串行时多图请求的首字全压在这上面。
            # return_exceptions 避免本轮回退时把上传异常变成「未取回的任务异常」。
            upload_task = asyncio.ensure_future(
                asyncio.gather(
                    *(upload_image_id(url) for url in urls),
                    return_exceptions=True,
                )
            )
            # 原生历史预算 = 模型输入上限 × 通道占比。0 表示不主动裁剪，
            # 交给上游决定；换算成字符要用同一会话实测的字符/token，估算值
            # 对代码类内容会低估，导致超限请求被原样发出去。
            input_limit = _prompt_token_limit(resolved)
            native_ratio = float(getattr(config, "native_history_ratio", 0) or 0)

        async def prepare_create() -> None:
            """新建原生任务：渲染、建 body。只在新会话轮跑。"""

            nonlocal body, path, replay_messages, replay_reason, turn_args

            token_budget = int(input_limit * native_ratio) if native_ratio > 0 else 0
            configured = int(getattr(config, "native_history_chars", 0) or 0)
            history_ratio, history_source = _history_ratio(conversation_key)
            trim_ratio = history_ratio if history_source == "measured" else 0.0
            # 工具结果里的图片：上游重放只读工具消息的文字，图片块会被丢掉。
            # 先上传，正文换成引用文字，图片本身作为本轮附件提交。
            tool_urls = native_agent.tool_image_urls(replay_messages)
            tool_upload_task = (
                asyncio.ensure_future(
                    asyncio.gather(
                        *(upload_image_id(url) for url in tool_urls),
                        return_exceptions=True,
                    )
                )
                if tool_urls
                else None
            )
            # 先等两边上传结果再渲染：工具结果图片要按成功与否写不同引用。
            uploaded = await upload_task if urls else []
            tool_uploaded = await tool_upload_task if tool_upload_task else []
            image_ids: list[str] = []
            uploaded_images: list[tuple[str, str]] = []
            for url, image_id in zip(urls, uploaded):
                if not isinstance(image_id, str) or not image_id:
                    # 重试后仍失败就跳过这张，其余图片照常上传。
                    logger.warning(
                        "native image upload failed, skipping one image account=%s",
                        record.id,
                    )
                    continue
                image_ids.append(image_id)
                uploaded_images.append((image_id, _image_media_type(url)))
            if urls and not image_ids:
                # 全部失败时不能继续：模型只能看到文字，看不到图，比退回
                # IDE 文本桥接（图片可直传）更差。
                raise native_agent.NativeUnavailable("image upload failed")
            tool_uploads: dict[str, str] = {}
            for url, image_id in zip(tool_urls, tool_uploaded):
                if isinstance(image_id, str) and image_id:
                    tool_uploads[url] = image_id
                    image_ids.append(image_id)
                else:
                    tool_uploads[url] = ""
                    logger.warning(
                        "native tool image upload failed, skipping account=%s",
                        record.id,
                    )
            if tool_uploads:
                replay_messages = native_agent.mark_tool_images(
                    replay_messages, tool_uploads
                )
            if uploaded_images:
                # 只记用户图片：工具结果图片每轮重放都会重新附带，写进历史
                # 会让 [历史图片 #n] 的序号与正文对不上。
                image_store.append(image_key, uploaded_images)
            history_context = input_limit
            render_stats: dict[str, Any] = {}
            prompt = native_agent.render_messages(
                replay_messages,
                0,
                image_refs=None if carry is not None else history_images,
                attached_image_index=native_agent.last_user_image(
                    replay_messages
                )[0],
            )
            history_budget, need_trim = _native_trim_budget(
                prompt,
                token_budget,
                configured,
                trim_ratio,
            )
            if need_trim:
                prompt = native_agent.render_messages(
                    replay_messages,
                    history_budget,
                    image_refs=history_images,
                    stats=render_stats,
                    attached_image_index=native_agent.last_user_image(
                        replay_messages
                    )[0],
                )
            else:
                render_stats.update(
                    {
                        "before": len(prompt),
                        "after": len(prompt),
                        "truncated": False,
                        "estimated_tokens": ide_chat._estimate_tokens(prompt),
                    }
                )
            # 历史图片的查看方式写在 view_image 的工具描述里，不再在 prompt 末尾
            # 追加说明段落：它紧贴用户消息，会被当成用户本轮输入的一部分。
            prompt += native_agent.prompt_rules(
                native_choice, payload.parallel_tool_calls, entries
            )
            if use_v5:
                if carry is not None:
                    # 历史已经在上下文里，提示词只是这段对话新来的一条输入
                    prompt = native_v5.prompt_with_tool_rules(
                        prompt, entries, native_v5.RESUME_TOOL_RULE
                    )
                else:
                    prompt = native_v5.prompt_with_tool_rules(prompt, entries)
                    # 被拒绝的直接调用只在重建时提醒：原样重发会得到同样的结果
                    prompt += retry_note
                prompt_tokens = ide_chat._estimate_tokens(prompt)
                v5_prompt_limit = min(
                    native_v5.MAX_PROMPT_TOKENS,
                    max(0, _prompt_token_limit(resolved) - 8000),
                )
                if prompt_tokens > v5_prompt_limit:
                    raise native_agent.NativeUnavailable(
                        "native v5 prompt exceeds safe max context"
                    )
                # 大上下文本来就要带标记，turn 上记的是这种情况（与开关无关）；
                # 开了跳过压缩时，每个请求都带标记，上游就不再要求压缩。
                after_compaction = (
                    prompt_tokens >= native_v5.COMPACTION_NUDGE_TOKENS
                )
                skip_compaction = native_v5.skip_compaction(config)
                user_message_id = "m_" + uuid.uuid4().hex[:16]
                agent_run_id = "r_" + uuid.uuid4().hex[:16]
                # 带着历史新建上下文：历史条目随请求内联发送。只报历史编号不行，
                # 上游不会报错，但模型看不到之前的对话。adapt_v5 会把内联的条目
                # 记到这一轮上，上游要求补发历史时可以就地重发。
                carried = list(carry[0].histories) if carry is not None else []
                carried_ids = list(carry[0].history_ids) if carry is not None else []
                v5_turn = native_agent.NativeTurn(
                    conversation_id=conversation_id,
                    session_id=conversation_id,
                    agent_run_id=agent_run_id,
                    request_seq=1,
                    protocol="v5",
                    user_message_id=user_message_id,
                    after_compaction=after_compaction,
                )
                body = native_v5.build_new_body(
                    resolved,
                    entries,
                    prompt=prompt,
                    turn=v5_turn,
                    effort=effective_effort,
                    image_ids=image_ids,
                    history_id_list=carried_ids or None,
                    histories=carried or None,
                    after_compaction=skip_compaction or after_compaction,
                )
                logger.info(
                    "native v5 create: model=%s mode=2 prompt_chars=%d tokens=%d "
                    "limit=%d after_compaction=%s tools=%d",
                    (body.get("run_context") or {}).get("agent", {}).get("model_name"),
                    len(prompt),
                    prompt_tokens,
                    v5_prompt_limit,
                    skip_compaction or after_compaction,
                    len(entries),
                )
                if carry is not None:
                    logger.info(
                        "native v5 carry: source=%s histories=%d history_bytes=%d "
                        "new_msgs=%d",
                        carry[0].conversation_id[:8],
                        len(carried_ids),
                        len(json.dumps(carried, ensure_ascii=False)),
                        len(carry[1]),
                    )
                path = native_v5.GENERATE_PATH
                turn_args = dict(
                    conversation_id=conversation_id,
                    session_id=conversation_id,
                    agent_run_id=agent_run_id,
                    request_seq=1,
                    protocol="v5",
                    context_id="",
                    user_message_id=user_message_id,
                    history_ids=[],
                    histories=[],
                    after_compaction=after_compaction,
                )
            else:
                # 原生任务只认上传后的引用编号；图片上传已在渲染前完成。
                body = native_agent.build_create_body(
                    resolved,
                    config,
                    device,
                    conversation_id=conversation_id,
                    prompt=prompt,
                    entries=entries,
                    effort=effective_effort,
                    image_ids=image_ids,
                    session_id=session_id,
                )
                logger.info(
                    "native create: agent_type=%s function=%s mode=%s "
                    "extra_keys=%s prompt_chars=%d",
                    body.get("agent_type"),
                    body.get("function"),
                    body.get("mode_type"),
                    sorted(str(key) for key in (body.get("extra_config") or {}).keys()),
                    len(prompt),
                )
                path = native_agent.CREATE_PATH
                turn_args = dict(
                    conversation_id=conversation_id,
                    session_id=session_id or conversation_id,
                    request_seq=1,
                )
            # 诊断日志：这一轮为什么新建任务而不是续接、重放了多少内容。
            if not replay_reason:
                if session is None:
                    replay_reason = "no_session"
                elif not matched:
                    replay_reason = "pending_mismatch"
                elif record.id != session.account_id:
                    replay_reason = "account_changed"
            logger.info(
                "native turn plan: mode=%s reason=%s msgs=%d pending=%d "
                "prompt_chars=%d truncated=%s limit=%d "
                "tokens=%d budget=%d ratio=%.2f/%s",
                "carry" if carry is not None else "replay",
                replay_reason,
                len(payload.messages),
                len(session.pending) if session is not None else 0,
                len(prompt),
                "...[history truncated]..." in prompt,
                history_budget,
                ide_chat._estimate_tokens(prompt),
                token_budget,
                history_ratio,
                history_source,
            )
            if render_stats.get("truncated"):
                # 只在真的兜底裁剪时记一行：会话、预算、比例来源、裁前裁后，
                # 以及保留/丢弃/裁半的块数——排查「模型看不见用户消息」时
                # 一眼能看出是整块被丢还是被裁。
                logger.info(
                    "history trim: conv=%s model=%s context=%d budget=%d "
                    "ratio=%.2f source=%s before=%d kept=%d msgs=%d "
                    "blocks_kept=%s blocks_dropped=%s blocks_clipped=%s",
                    conversation_key[:8],
                    payload.model,
                    history_context,
                    history_budget,
                    history_ratio,
                    history_source,
                    render_stats.get("before", 0),
                    render_stats.get("after", 0),
                    len(payload.messages),
                    render_stats.get("kept_blocks", "-"),
                    render_stats.get("dropped_blocks", "-"),
                    render_stats.get("clipped_blocks", "-"),
                )
            # 整段重放时的字符/token 比例可以回填。
            # 按 request_id 记，避免并发分支把各自的字符数/用量配错对。
            # 带历史新建上下文时提示词只是一条新消息，比例不能回填。
            _LAST_RENDER[request_id] = (
                len(prompt),
                "carry" if carry is not None else "replay",
            )
            if len(_LAST_RENDER) > 512:
                _LAST_RENDER.clear()

        async def prepare() -> AsyncIterator[dict[str, Any]]:
            """接起这一轮：续接轮直接提交，新会话先建任务。"""

            nonlocal turn

            if not continuation and not resume_v5:
                await prepare_create()

            # 本轮的原生状态。空响应重试时每次重新构造，避免上一轮的
            # task_id / pending 混进新一轮。
            turn_conversation = (
                session.conversation_id
                if (continuation or resume_v5)
                else conversation_id
            )
            if turn is None:
                turn = native_agent.NativeTurn(**turn_args)
            # 诊断：这一轮账单按哪个 id 查，出问题时可据此直接问上游
            logger.info(
                "native billing target: usage=%s conversation=%s session=%s path=%s",
                turn.usage_id,
                turn.conversation_id,
                turn.session_id,
                path,
            )

            # 账单基线查询与账号节流并行，基本不增加请求延迟。
            gate_state = {"entered": False}

            async def enter_gate() -> None:
                gate_state["entered"] = await native_agent.gate(
                    record.id, float(getattr(config, "native_interval", 0) or 0)
                )

            try:
                await asyncio.gather(
                    enter_gate(),
                    native_billing_tracker.before(
                        turn.usage_id, secrets.token, request_id, record.id, payload.model
                    ),
                )
            except BaseException:
                if gate_state["entered"]:
                    gate_state["entered"] = False
                    native_agent.gate_release(record.id)
                raise

            def release_gate() -> None:
                """这次请求结束：把账号的 gate 在途计数还回去。"""

                if gate_state["entered"]:
                    gate_state["entered"] = False
                    native_agent.gate_release(record.id)
            # 空轮（没有正文、思考或调用）多半是上游偶发的空响应：同账号重开
            # 一次再试，而不是立刻回退文本通道。只补一次：传输层已按设置重试，
            # 两层都用满会把请求拖成几十次。续接轮不重试，避免重复回灌工具结果。
            empty_retries = (
                1
                if native_agent.retry_count(config) > 0
                and not (continuation or resume_v5)
                else 0
            )
            while True:
                if use_v5:
                    adapted = native_v5.adapt_v5(
                        config,
                        secrets.token,
                        record.user_id,
                        device,
                        turn,
                        body,
                        back_map,
                        transport=transport,
                        client=async_client,
                        retries=(
                            native_agent.retry_count(config)
                            if not continuation
                            else 0
                        ),
                        auto_tool=v5_auto_tool,
                        internal_tools={native_agent.VIEW_IMAGE_NAME},
                    )
                else:
                    raw = native_agent.stream_native(
                        config,
                        secrets.token,
                        record.user_id,
                        device,
                        body,
                        path,
                        transport=transport,
                        client=async_client,
                    )
                    adapted = native_agent.adapt(
                        raw,
                        turn,
                        back_map,
                        subagent,
                        early_header=bool(config.native_early_tool_header),
                    )
                try:
                    buffered, ok = await _preflight(adapted)
                except native_agent.NativeUnavailable as exc:
                    await adapted.aclose()
                    await native_billing_tracker.drop(turn.usage_id, request_id)
                    release_gate()
                    # busy/transient 时原会话状态仍有效，重试会继续用它；
                    # 其它失败才清理，避免重建时续上坏上下文。
                    if not use_v5 or native_v5.error_kind(exc) not in {"busy", "transient"}:
                        reset_native_state(turn_conversation)
                    raise
                except BaseException:
                    await adapted.aclose()
                    await native_billing_tracker.drop(turn.usage_id, request_id)
                    release_gate()
                    raise
                if ok:
                    break
                await adapted.aclose()
                if empty_retries <= 0:
                    await native_billing_tracker.drop(turn.usage_id, request_id)
                    release_gate()
                    # 只丢任务状态；客户端历史已和任务脱节，下一轮整段重放。
                    native_store.clear(conversation_key, turn_conversation)
                    raise native_agent.NativeUnavailable(
                        "native turn finished without any payload"
                    )
                empty_retries -= 1
                logger.info(
                    "native turn finished without any payload; retrying (%d left)",
                    empty_retries,
                )
                await asyncio.sleep(1.0)
                # 换一个干净的 turn：失败那次可能已经记了半截 history id。
                # 计费轮保留：重试成功的那一轮仍用同一个 request_id 结算。
                turn = native_agent.NativeTurn(**turn_args)

            # 一轮的收尾事件：工具调用与完成信号。先攒着不发给下游，等确认这一轮
            # 不需要网关代答再放行。
            turn_end_events = {"tool_call", "turn_completion", "done", "workflow_finish"}
            # 最后一轮的原生状态。网关代答会多跑几轮，以最后一轮为准。
            final = {"turn": turn}

            def persist() -> None:
                last = final["turn"]
                keep_v5 = bool(
                    last.protocol == "v5"
                    and last.context_id
                    and last.history_ids
                )
                if keep_v5 or (
                    last.pending
                    and (
                        last.task_id
                        or last.protocol == "v5"
                        or last.context_id
                    )
                ):
                    native_store.save(
                        native_agent.NativeSession(
                            conversation_key=conversation_key,
                            conversation_id=last.conversation_id,
                            task_id=last.task_id,
                            agent_run_id=(
                                last.agent_run_id
                                or (session.agent_run_id if session else "")
                            ),
                            account_id=record.id,
                            request_seq=last.request_seq,
                            pending=last.pending,
                            protocol=last.protocol or "v3",
                            context_id=last.context_id,
                            user_message_id=last.user_message_id,
                            history_ids=list(last.history_ids),
                            histories=list(last.histories),
                            auto_results=list(last.auto_results),
                            after_compaction=last.after_compaction,
                            family=conversation_family,
                            model=model_key,
                        )
                    )
                    if carry is not None:
                        # 旧上下文的历史已经带进新上下文，这段对话之后都从新上下文
                        # 走；旧上下文缺少之后的对话，不能再被续接。
                        native_store.clear(
                            carry[0].conversation_key, carry[0].conversation_id
                        )
                else:
                    native_store.clear(conversation_key, last.conversation_id)

            async def chained() -> AsyncIterator[dict[str, Any]]:
                """把一次下游请求需要的所有原生轮次接成一条流。

                模型调了客户端没有声明的上游内置工具时，不把调用交给客户端：网关
                直接回灌一条「不可用」的工具结果，接着读下一轮，下游看到的是一条
                连续的回答。代答没接上就按原来的流程走完这一轮：那个调用会被翻译
                层按「客户端没声明」丢掉，与代答之前一致。
                """

                rounds = 0
                try:
                    source = _chain_events(buffered, adapted)
                    while True:
                        tail: list[dict[str, Any]] = []
                        async for event in source:
                            # 只扣住收尾事件（工具调用与完成信号）：它们可能被网关
                            # 代答，提前下发会把不该交给客户端的调用暴露出去。
                            # 思考与正文必须立刻放行：上游常在生成调用参数前后继续
                            # 输出思考，一并扣住会让思考中途停住、整轮结束才继续。
                            if event.get("event") in turn_end_events:
                                tail.append(event)
                                continue
                            yield event

                        # 网关内部工具（历史图片 view_image、截断结果读取
                        # read_tool_result）：不交给下游客户端，直接回灌结果。
                        internal_calls: list[tuple[dict[str, Any], str, str]] = []
                        other_calls: list[dict[str, Any]] = []
                        for item in final["turn"].pending or []:
                            if not isinstance(item, Mapping) or not item.get("name"):
                                continue
                            client_name, client_args = native_agent.client_call(
                                str(item.get("name")),
                                str(item.get("arguments") or "{}"),
                                back_map,
                            )
                            if client_name in {
                                native_agent.VIEW_IMAGE_NAME,
                                READ_TOOL_RESULT_NAME,
                            }:
                                internal_calls.append(
                                    (dict(item), client_name, client_args)
                                )
                            else:
                                other_calls.append(dict(item))
                        if internal_calls and not other_calls:
                            try:
                                last = final["turn"]
                                reply = native_agent.NativeTurn(
                                    conversation_id=last.conversation_id,
                                    session_id=last.session_id,
                                    task_id=last.task_id,
                                    agent_run_id=last.agent_run_id,
                                    request_seq=last.request_seq + 1,
                                )
                                contents: dict[str, str] = {}
                                images: dict[str, list[dict[str, Any]]] = {}
                                for item, client_name, client_args in internal_calls:
                                    call_id = str(item.get("id") or "")
                                    if client_name == READ_TOOL_RESULT_NAME:
                                        try:
                                            args = json.loads(client_args or "{}")
                                            if not isinstance(args, Mapping):
                                                args = {}
                                        except ValueError:
                                            args = {}
                                        contents[call_id] = tool_result_store.read_chunk(
                                            str(args.get("tool_call_id") or ""),
                                            offset=int(args.get("offset") or 0),
                                            limit=int(args.get("limit") or 4000),
                                        )
                                        continue
                                    index = 0
                                    try:
                                        args = json.loads(client_args or "{}")
                                        if isinstance(args, Mapping):
                                            index = int(args.get("index") or 0)
                                    except (ValueError, TypeError):
                                        index = 0
                                    ref = image_store.get(image_key, index)
                                    if ref:
                                        contents[call_id] = f"已查看历史图片 #{index}"
                                        images[call_id] = [
                                            {
                                                "url": ref["image_id"],
                                                "media_type": ref["media_type"],
                                            }
                                        ]
                                    else:
                                        contents[call_id] = f"没有找到历史图片 #{index}"
                                body = native_agent.build_commit_body(
                                    conversation_id=last.conversation_id,
                                    task_id=last.task_id,
                                    request_seq=reply.request_seq,
                                    pending=[item for item, _n, _a in internal_calls],
                                    contents=contents,
                                    user_id=record.user_id,
                                    device_id=device.device_id,
                                    images=images,
                                )
                                # 代答轮次是同一请求内的串行续轮，不是并发起跑，
                                # 不再走账号节流闸；前面的轮次已经占着在途计数。
                                source = native_agent.adapt(
                                    native_agent.stream_native(
                                        config,
                                        secrets.token,
                                        record.user_id,
                                        device,
                                        body,
                                        native_agent.COMMIT_PATH,
                                        transport=transport,
                                        client=async_client,
                                    ),
                                    reply,
                                    back_map,
                                    subagent,
                                    early_header=bool(config.native_early_tool_header),
                                )
                                try:
                                    head, ok = await _preflight(source)
                                except BaseException:
                                    await source.aclose()
                                    raise
                                if not ok:
                                    await source.aclose()
                                    raise native_agent.NativeUnavailable(
                                        "view_image turn finished without payload"
                                    )
                                source = _chain_events(head, source)
                            except Exception as exc:
                                logger.warning(
                                    "native view_image failed, finishing the turn: %s",
                                    exc,
                                )
                                for event in tail:
                                    yield event
                                return
                            final["turn"] = reply
                            rounds += 1
                            continue

                        unsupported = (
                            native_agent.unsupported_calls(
                                final["turn"], back_map, subagent
                            )
                            if rounds < native_agent.MAX_AUTO_ROUNDS
                            else []
                        )
                        if not unsupported:
                            for event in tail:
                                yield event
                            return
                        logger.info(
                            "native upstream called tools the client does not provide "
                            "%s; replying on its behalf",
                            sorted({str(item.get("name") or "") for item in unsupported}),
                        )
                        try:
                            last = final["turn"]
                            reply = native_agent.NativeTurn(
                                conversation_id=last.conversation_id,
                                session_id=last.session_id,
                                task_id=last.task_id,
                                agent_run_id=last.agent_run_id,
                                request_seq=last.request_seq + 1,
                            )
                            ids = [str(item.get("id") or "") for item in unsupported]
                            body = native_agent.build_commit_body(
                                conversation_id=last.conversation_id,
                                task_id=last.task_id,
                                request_seq=reply.request_seq,
                                pending=unsupported,
                                contents={
                                    call_id: native_agent.UNSUPPORTED_TOOL_RESULT
                                    for call_id in ids
                                },
                                failed=ids,
                                user_id=record.user_id,
                                device_id=device.device_id,
                            )
                            # 代答的几轮不单独查账单基线：它们的用量会并进本轮的增量里；
                            # 也不走账号节流闸：这是同一请求内的串行续轮，不是并发起跑。
                            source = native_agent.adapt(
                                native_agent.stream_native(
                                    config,
                                    secrets.token,
                                    record.user_id,
                                    device,
                                    body,
                                    native_agent.COMMIT_PATH,
                                    transport=transport,
                                    client=async_client,
                                ),
                                reply,
                                back_map,
                                subagent,
                                early_header=bool(config.native_early_tool_header),
                            )
                            try:
                                head, ok = await _preflight(source)
                            except BaseException:
                                await source.aclose()
                                raise
                            if not ok:
                                await source.aclose()
                                raise native_agent.NativeUnavailable(
                                    "auto-reply turn finished without any payload"
                                )
                            source = _chain_events(head, source)
                        except Exception as exc:
                            logger.warning(
                                "native auto-reply failed, finishing the turn as before: %s",
                                exc,
                            )
                            for event in tail:
                                yield event
                            return
                        final["turn"] = reply
                        rounds += 1
                finally:
                    last_turn = final.get("turn") or turn
                    if (
                        use_v5
                        and getattr(last_turn, "context_id", "")
                        and not getattr(last_turn, "completed", False)
                    ):
                        try:
                            await asyncio.wait_for(
                                native_v5.stop_v5(
                                    config,
                                    secrets.token,
                                    record.user_id,
                                    device,
                                    last_turn.context_id,
                                    "cancel",
                                    transport=transport,
                                    client=async_client,
                                ),
                                timeout=5,
                            )
                        except Exception:
                            logger.debug(
                                "native v5 stop on disconnect failed",
                                exc_info=True,
                            )
                    try:
                        persist()
                    except Exception:
                        logger.exception("failed to persist native session")
                    release_gate()

            return chained()

        stream = await prepare()
        if payload.stream:
            # 排队等首字时先发一条「上游模型繁忙」，别让客户端对着空白等
            stream = _queue_notice_stream(stream)
        return stream, turn

    @router.post("/v1/chat/completions")
    async def chat_completions(
        payload: ChatRequest,
        request: Request,
        auth: ApiAuth = Depends(authorize),
    ) -> Any:
        if not auth.allows("chat"):
            raise HTTPException(status_code=403, detail="api key scope denied")
        # tool_choice 指向未声明的工具时直接 400：静默忽略会让客户端以为
        # 模型“忘了调用”，实际是参数写错了。
        forced = payload.tool_choice if isinstance(payload.tool_choice, Mapping) else {}
        forced_name = ""
        if forced:
            function = forced.get("function")
            if isinstance(function, Mapping):
                forced_name = str(function.get("name") or "")
            else:
                forced_name = str(forced.get("name") or "")
        if forced_name:
            declared = set()
            for definition in payload.tools or []:
                if not isinstance(definition, Mapping):
                    continue
                function = definition.get("function")
                if not isinstance(function, Mapping):
                    function = definition
                name = str(function.get("name") or "")
                if name:
                    declared.add(name)
            if forced_name not in declared:
                raise HTTPException(
                    status_code=400,
                    detail=f"tool_choice references undeclared tool {forced_name!r}",
                )
        # 请求指纹清洗只改系统提示和工具描述里的客户端名称。放在会话键计算
        # 之前，同一会话每次请求看到的内容才一致。
        if getattr(config, "fingerprint_clean", False):
            fingerprint.clean_request(payload.messages, payload.tools)
        started = time.time()
        request_id = "req_" + uuid.uuid4().hex
        # 协议适配层（Anthropic / Responses）会先把真实入口写进 state，
        # 用量日志按入口区分，避免不同协议的流量混在一起。
        endpoint_path = str(
            getattr(request.state, "trae_endpoint", "") or "/v1/chat/completions"
        )

        # 实际走的通道：native / raw（IDE 文本桥）/ web，写进日志供后台区分
        # 「原生调用」与「回退文本桥」。
        transport_used = ""

        def _record_usage(**kwargs: Any) -> None:
            record_usage(
                endpoint=endpoint_path, transport=transport_used, **kwargs
            )
        client_ip = request_ip(request)
        client_name = (
            request.headers.get("x-trae-client", "").strip()
            or request.headers.get("x-client-name", "").strip()
            or "api"
        )
        if getattr(config, "auto_update", False):
            # 自动更新要等到没有请求在处理时才重启：记下最近一次收到请求的时刻
            try:
                db.set_setting(
                    update_service.LAST_REQUEST_KEY, json.dumps(time.time())
                )
            except Exception:
                logger.debug("failed to note request time", exc_info=True)
        first_token_ms = 0
        conversation_key, explicit_key, explicit_session_id = _conversation_key(
            payload, request, auth.key_id or auth.name
        )
        conversation_family = _conversation_family(
            payload, request, auth.key_id or auth.name
        )
        image_key = _image_scope(conversation_key, explicit_key, client_ip)
        public_conversation_id = (
            explicit_session_id if explicit_key else conversation_key
        )
        # 远程图片直链：上游不会代抓，进通道前统一下载成 data URL。放在会话
        # 键之后：图片块参与会话指纹，先下载会把键从 URL 变成 base64，
        # 升级或下载抖动时同一会话的账号粘性与原生任务会丢。
        await _inline_remote_images(payload.messages, transport=transport)
        # 带工具结果的轮次允许直接收尾：客户端常在每轮都传
        # tool_choice=required，模型拿到结果后正常回答，此时再强制
        # 调用会被判成“没调工具”，进而换号重建任务。
        has_tool_result = any(
            isinstance(message, Mapping)
            and str(message.get("role") or "").lower() == "tool"
            for message in payload.messages
        )
        effective_tool_choice = None if has_tool_result else payload.tool_choice
        requested_account = _requested_account_id(payload, request)
        prefer_max = True
        requested_effort = str(payload.reasoning_effort or "").strip()
        # Key 级账号绑定：空表示全部账号；非空时只在这些账号里挑号。
        # 绑定的账号全不可用时严格 503，不回落其他账号，否则绑定等于没绑。
        allowed = allowed_scope(auth)
        native_tools_enabled = (
            getattr(config, "native_tools", False)
            and bool(payload.tools)
            and payload.tool_choice != "none"
        )
        # 显式指定账号优先；否则用对话绑定，但空闲太久或已吃掉该账号
        # 两成额度时会放弃绑定，交给下面的选号重新分配
        preferred = (
            requested_account
            or account_router.affinity_or_rotate(conversation_key)
            or ""
        )
        if allowed is not None and preferred and preferred not in allowed:
            # 绑定前留下的旧会话绑定不在白名单内，忽略它重新选号
            preferred = ""
        if requested_account:
            # 显式指定账号（测试台、排障）是一次定点测试：只允许用这一个号，
            # 它不可用或出错时直接报错，不换号重试——否则测的是别的账号。
            allowed = {requested_account}
            if native_tools_enabled:
                preferred = requested_account
        # 原生任务只存在于发起它的账号上，续接工具结果必须回到同一账号。
        if (
            getattr(config, "native_tools", False)
            and payload.tools
            and payload.tool_choice != "none"
        ):
            try:
                candidates = native_store.list(conversation_key)
            except Exception:
                candidates = []
            native_session = next(
                (
                    item
                    for item in candidates
                    if native_agent.pending_for_messages(item, payload.messages)[0]
                ),
                candidates[0] if candidates else None,
            )
            if native_session and native_session.account_id:
                matched, _contents = native_agent.pending_for_messages(
                    native_session, payload.messages
                )
                if matched and (
                    allowed is None or native_session.account_id in allowed
                ):
                    preferred = native_session.account_id
        active = account_router.active(allowed)
        if not active:
            detail = (
                "no allowed account for this api key"
                if allowed is not None
                else "no active account"
            )
            _record_usage(
                request_id=request_id,
                auth=auth,
                account_id="",
                model=payload.model,
                status=503,
                usage=None,
                first_token_ms=0,
                started=started,
                error=detail,
            )
            raise HTTPException(status_code=503, detail=detail)
        failovers = max(0, int(config.account_failover_limit or 0))
        max_attempts = min(len(active), failovers + 1)
        if requested_account:
            # 指定账号时不换号：失败就按这个号的结果报错，不换别的号重试
            max_attempts = 1
        allowed_attempts = max_attempts
        empty_retries = 0
        exclude: set[str] = set()
        refreshed: set[str] = set()
        attempts = 0
        last_error: Optional[BaseException] = None
        # 全部尝试都失败时也要能定位账号：以前这些记录写的是空串，
        # 4031/502 在后台根本查不到是哪个号出的问题。
        last_account_id = ""
        last_catalog: dict[str, Any] = {}
        last_failure: Optional[tuple[int, str]] = None
        same_failure = 0
        switch_replays = 0
        detached_tries = 0

        def repeated_failure(exc: UpstreamError) -> bool:
            """Stop failover when consecutive accounts report the same error."""

            nonlocal last_failure, same_failure
            if not (
                exc.status_code == 0
                or exc.status_code == 429
                or exc.status_code >= 500
            ):
                return False
            signature = (exc.status_code, str(exc).strip())
            if signature == last_failure:
                same_failure += 1
            else:
                last_failure = signature
                same_failure = 1
            return same_failure >= 2

        def handle_detached(record: Any, exc: UpstreamError) -> bool:
            """4031：这个号已经没有这个模型，换下一个号继续试。

            这类错误按「账号 × 模型」记到次日 0 点，对当前请求只意味着换号。
            连续两个号报同一个 4031 不代表请求本身有问题，提前收手会把后面
            健康的号白白丢掉（实测第二次就停，正好撞在另一批坏号上）。
            最多试 MODEL_DETACHED_ACCOUNT_TRIES 个号。

            返回 True 表示继续换号，False 表示到达上限、按原逻辑收尾。
            """

            nonlocal allowed_attempts, detached_tries, switch_replays
            note_model_detached(record.id, payload.model)
            detached_tries += 1
            if detached_tries >= MODEL_DETACHED_ACCOUNT_TRIES:
                return False
            # 不占普通换号预算：默认只允许 2 次，不够穿过一批坏号。
            allowed_attempts = max(
                allowed_attempts, min(len(active), attempts + 1)
            )
            # 会话状态挂在被摘除的号上时，「已整段重放」会跳过其余候选；
            # 每个 4031 补回一次重放额度，让换号真的能落到健康号上。
            switch_replays = max(0, switch_replays - 1)
            return True

        def retry_after_auth_error(record: Any, status_code: int) -> bool:
            """Refresh an account once on 401/403 and let the loop retry it."""
            if status_code not in {401, 403} or record.id in refreshed:
                return False
            refreshed.add(record.id)
            result = refresher.refresh(record.id, force=True)
            if not result.ok:
                return False
            exclude.discard(record.id)
            return True

        def mark_credits_exhausted(record: Any, detail: str) -> None:
            """积分不足（1008/4008）：余额压 0、冷却一天并记录事件。"""

            try:
                accounts.mark_credits_spent(record.id)
            except Exception:
                logger.debug("failed to mark credits spent", exc_info=True)
            text = str(detail or "")[:500]
            try:
                accounts.log_event(record.id, "credit_exhausted", text)
            except Exception:
                logger.debug("failed to log credits exhausted", exc_info=True)
            logger.info(
                "account %s reported quota exhausted; effective credits set to 0",
                record.id,
            )
            account_router.mark_credits_exhausted(record, text)

        def note_failure(
            record: Any, status_code: int, detail: str, exc: Optional[BaseException] = None
        ) -> None:
            """记录账号故障；额度不足时改走积分耗尽处理。"""

            if exc is not None and _credits_exhausted(exc):
                mark_credits_exhausted(record, str(exc))
                return
            account_router.mark_failure(record, status_code, detail)

        async def open_v5_with_recovery(
            record: Any,
            secrets: Any,
            device: Any,
            resolved: Mapping[str, Any],
            payload: ChatRequest,
            conversation_key: str,
            image_key: str,
            effective_effort: str,
            request_id: str,
            conversation_family: str,
        ) -> tuple[AsyncIterator[dict[str, Any]], Any]:
            """打开 V5 原生通道：busy/存储抖动先重试，上下文失效则重建 V5 上下文。"""

            busy_delays = list(V5_BUSY_RETRY_DELAYS)
            transient_delays = list(V5_TRANSIENT_RETRY_DELAYS)
            rebuilt = False
            pending_rebuild = False

            async def open_once(rebuild: bool) -> tuple[AsyncIterator[dict[str, Any]], Any]:
                return await _open_native(
                    record,
                    secrets,
                    device,
                    resolved,
                    payload,
                    conversation_key,
                    image_key,
                    effective_effort,
                    request_id,
                    protocol="v5",
                    conversation_family=conversation_family,
                    rebuild=rebuild,
                )

            while True:
                try:
                    if pending_rebuild:
                        pending_rebuild = False
                        return await open_once(True)
                    return await open_once(False)
                except native_agent.NativeUnavailable as exc:
                    kind = native_v5.error_kind(exc)
                    if kind == "busy" and busy_delays:
                        delay = busy_delays.pop(0)
                        logger.info(
                            "native v5 context busy; retrying in %.1fs: %s",
                            delay,
                            str(exc)[:160],
                        )
                        await asyncio.sleep(delay)
                        continue
                    if kind == "transient" and transient_delays:
                        delay = transient_delays.pop(0)
                        logger.info(
                            "native v5 transient error; retrying in %.1fs: %s",
                            delay,
                            str(exc)[:160],
                        )
                        await asyncio.sleep(delay)
                        continue
                    if kind == "rebuild" and not rebuilt:
                        rebuilt = True
                        pending_rebuild = True
                        logger.info(
                            "native v5 context unavailable; rebuilding v5 context: %s",
                            str(exc)[:160],
                        )
                        try:
                            for item in native_store.list(conversation_key):
                                if (
                                    getattr(item, "account_id", "") == record.id
                                    and str(getattr(item, "protocol", "v3") or "v3")
                                    == "v5"
                                ):
                                    native_store.clear(
                                        conversation_key, item.conversation_id
                                    )
                        except Exception:  # noqa: BLE001
                            logger.debug(
                                "failed to clear stale v5 sessions", exc_info=True
                            )
                        continue
                    raise

        while attempts < allowed_attempts:
            record = account_router.choose(
                preferred=preferred if attempts == 0 and not exclude else "",
                exclude=exclude,
                allowed=allowed,
            )
            if record is None:
                break
            exclude.add(record.id)
            # 4031 摘除过的账号不再选：换号重试只会在它身上再失败一次。
            if model_detached(record.id, payload.model):
                logger.info(
                    "skipping account %s: model %s detached",
                    record.id,
                    payload.model,
                )
                continue
            catalog, resolved = _resolve(record.id, payload.model, prefer_max)
            last_catalog = catalog
            if not resolved:
                continue
            if getattr(config, "global_ide", False) and resolved.get("web"):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"model {payload.model} uses a web channel; "
                        "turn off global IDE or use an ide-/solo- model id"
                    ),
                )

            attempts += 1
            last_account_id = record.id
            logger.info(
                "attempt %d/%d account=%s", attempts, allowed_attempts, record.id
            )
            # 会话的原生任务不在本次账号上时，这一轮只能整段重放；
            # 一次请求里只重放一次，再换号也是把全量上下文重发一遍。
            owners = _state_owner_accounts(
                native_store,
                conversation_key,
                int(getattr(config, "native_history_ttl", 0) or 0),
            )
            if owners and record.id not in owners:
                if _switch_replay_blocked(owners, record.id, switch_replays):
                    logger.warning(
                        "skipping account %s: conversation state lives on %s "
                        "and this request already replayed the full history",
                        record.id,
                        ",".join(sorted(owners)),
                    )
                    # 只跳过这个账号：状态所在的账号若还可用，后面能
                    # 便宜地续上；都不在就按原样以 503 收尾。
                    continue
                switch_replays += 1
                logger.info(
                    "conversation state lives on %s; full replay",
                    ",".join(sorted(owners)),
                )
            entry = resolved.get("entry") or {}
            context_window = int(
                entry.get("max_context") or entry.get("context_window") or 0
            )
            # 文本通道同样按通道占比裁；实测过字符/token 就换成字符预算，
            # 没实测时才退回按估算 token 的 80% 兜底。0 表示不主动裁。
            text_ratio = float(getattr(config, "text_history_ratio", 0) or 0)
            text_chars_budget = 0
            if text_ratio > 0:
                input_limit = _prompt_token_limit(resolved)
                ratio_value, ratio_src = _history_ratio(conversation_key)
                if ratio_src == "measured":
                    text_chars_budget = int(
                        input_limit * text_ratio * ratio_value
                    )
                    max_prompt_tokens = 0
                else:
                    max_prompt_tokens = (
                        max(4096, int(context_window * 0.8) - 2048)
                        if context_window > 0
                        else 0
                    )
            else:
                max_prompt_tokens = 0
            reasoning = entry.get("reasoning") or {}
            effective_effort = ""
            if requested_effort and reasoning.get("supported"):
                levels = [str(level) for level in reasoning.get("levels") or []]
                effective_effort = _nearest_reasoning_level(
                    requested_effort,
                    levels,
                    str(reasoning.get("default") or ""),
                )
            if explicit_key:
                session_id = explicit_session_id
            else:
                session_id = str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        "trae-mouth-session:"
                        + record.id
                        + "\x1f"
                        + conversation_key,
                    )
                )
            # 上游会话 id 每次请求独立。账单接口按会话结算，共用一个 id 时
            # 只能拿到累计值，算不出单次请求的真实成本；实测换 id 不影响
            # 模型绑定，也不影响工具循环（工具结果靠重发历史传递）。
            upstream_session_id = str(uuid.uuid4())

            account_router.acquire(record.id)
            stream: Optional[AsyncIterator[dict[str, Any]]] = None
            keep_stream = False
            try:
                try:
                    # refresh 走同步 HTTP，放线程里跑，避免阻塞事件循环
                    record, secrets, device = await asyncio.to_thread(
                        prepare_account, record
                    )
                except HTTPException as exc:
                    last_error = exc
                    if _should_failover_status(exc.status_code):
                        account_router.mark_failure(
                            record, exc.status_code, str(exc.detail)
                        )
                    continue

                web = bool(resolved.get("web"))
                if web and payload.tools and payload.tool_choice != "none":
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "work/remote channels do not support downstream "
                            "tool calls; use the default IDE model id for tools"
                        ),
                    )
                native_used = False
                native_turn = None
                billing_session_id = upstream_session_id
                if (
                    _native_enabled(payload, web)
                    and not native_unsupported(record.id, payload.model)
                ):
                    prefer_v5 = bool(getattr(config, "native_v5", False))
                    try:
                        try:
                            if prefer_v5:
                                stream, native_turn = await open_v5_with_recovery(
                                    record,
                                    secrets,
                                    device,
                                    resolved,
                                    payload,
                                    conversation_key,
                                    image_key,
                                    effective_effort,
                                    request_id,
                                    conversation_family,
                                )
                            else:
                                stream, native_turn = await _open_native(
                                    record,
                                    secrets,
                                    device,
                                    resolved,
                                    payload,
                                    conversation_key,
                                    image_key,
                                    effective_effort,
                                    request_id,
                                    protocol="v3",
                                    conversation_family=conversation_family,
                                )
                        except native_agent.NativeUnavailable as v5_exc:
                            if not prefer_v5:
                                raise
                            logger.warning(
                                "native v5 unavailable, falling back to v3: %s",
                                v5_exc,
                            )
                            stream, native_turn = await _open_native(
                                record,
                                secrets,
                                device,
                                resolved,
                                payload,
                                conversation_key,
                                image_key,
                                effective_effort,
                                request_id,
                                protocol="v3",
                            )
                        native_used = True
                        transport_used = "native"
                        billing_session_id = native_turn.conversation_id
                    except native_agent.NativeUnavailable as exc:
                        logger.warning(
                            "native tool channel unavailable, falling back: %s", exc
                        )
                        # 确定性失败记住一小段时间：下次同一账号与模型直接走
                        # 文本桥，不再先失败一次。瞬时故障不记。
                        if getattr(exc, "deterministic", False):
                            note_native_unsupported(record.id, payload.model)
                        stream = None
                    except UpstreamError as exc:
                        last_error = exc
                        logger.warning(
                            "native open failed: status=%s error=%s "
                            "attempt=%d/%d account=%s",
                            exc.status_code,
                            str(exc)[:200],
                            attempts,
                            allowed_attempts,
                            record.id,
                        )
                        if getattr(exc, "code", "") == "4031" and handle_detached(
                            record, exc
                        ):
                            continue
                        credits = _credits_exhausted(exc)
                        if credits:
                            mark_credits_exhausted(record, str(exc))
                        if _should_failover_status(exc.status_code) or credits:
                            if repeated_failure(exc):
                                break
                            if await asyncio.to_thread(retry_after_auth_error, record, exc.status_code):
                                attempts -= 1
                                continue
                            if exc.account_fault and not credits:
                                note_failure(
                                    record, exc.status_code, str(exc), exc
                                )
                            continue
                        raise
                if stream is None:
                    transport_used = "web" if web else "raw"
                    if web:
                        stream = web_chat.stream_chat(
                            config,
                            secrets.token,
                            record.user_id,
                            resolved,
                            payload.messages,
                            transport=transport,
                        )
                    body = ide_chat.build_body(
                        resolved,
                        payload.messages,
                        tools=payload.tools,
                        tool_choice=effective_tool_choice,
                        parallel_tool_calls=payload.parallel_tool_calls,
                        session_id=upstream_session_id,
                        reasoning_effort=effective_effort,
                        max_tool_result_chars=int(
                            config.tool_result_max_chars or 0
                        ),
                        max_history_chars=_merge_char_budget(
                            int(config.history_max_chars or 0), text_chars_budget
                        ),
                        max_history_messages=int(
                            config.history_max_messages or 0
                        ),
                        max_prompt_tokens=max_prompt_tokens,
                        # 文本桥接固定提醒「已执行的调用不要重跑」：它只在
                        # 回退通道生效，开关已让位给「工具调用提前显示」。
                        include_completed_calls=True,
                    )
                    # 这一轮实际发出的字符数，配合上游 usage 回填真实
                    # 字符/token；文本通道是主力，没有它比例永远学不到。
                    _LAST_RENDER[request_id] = (
                        sum(
                            ide_chat._history_message_size(item, False)
                            for item in body.get("messages") or []
                            if isinstance(item, Mapping)
                        ),
                        "replay",
                    )
                    stream = ide_chat.stream_raw(
                        config,
                        secrets.token,
                        record.user_id,
                        device,
                        resolved,
                        body,
                        transport=transport,
                        client=async_client,
                    )
                if not native_used and payload.stream:
                    # 文本/web 通道也会排队：和原生通道一致，先给客户端一条提示
                    stream = _queue_notice_stream(stream)
                tools_expected = (
                    not web
                    and bool(payload.tools)
                    and payload.tool_choice != "none"
                )
                # 带工具结果的轮次允许直接收尾（见上方 effective_tool_choice）
                # 返回客户端的输入 token 不低于这次请求自身的规模
                input_floor = _request_input_floor(payload)

                def build_translator() -> OpenAIStreamTranslator:
                    return OpenAIStreamTranslator(
                        payload.model,
                        tools_expected=tools_expected,
                        input_floor=input_floor,
                        reasoning_as_content=bool(config.reasoning_as_content),
                        tool_schemas=(
                            ide_chat.tool_schema_map(payload.tools)
                            if payload.tools and not web
                            else {}
                        ),
                        strict_tool_args=bool(config.strict_tool_args),
                        tools_required=(
                            not web
                            and bool(payload.tools)
                            and effective_tool_choice == "required"
                        ),
                        max_tokens=_int_limit(
                            payload.max_tokens or payload.max_completion_tokens
                        ),
                        stream_tool_args=bool(
                            getattr(config, "native_v5_stream_args", True)
                        ),
                    )

                translator = build_translator()

                def charge_failed_request() -> None:
                    """失败或被中断的请求：上游已经生成的部分同样消耗了积分。

                    账单只结算成功的请求，这部分消耗以前没有记到任何账号上，
                    两次积分校准之间本地余额就会偏高。这里按本地估算把它记进
                    账号的「已花」，余额闸值才能及时算进去；不请求上游。
                    要在用量记录写入之后调用。
                    """

                    try:
                        usage = (
                            translator.usage
                            if isinstance(translator.usage, Mapping)
                            else {}
                        )
                        produced = (
                            bool(usage)
                            or bool(translator.emitted_reasoning)
                            or bool(translator.emitted_content)
                            or bool(translator.calls)
                        )
                        # 还没开始生成就失败的请求（例如额度不足）没有消耗，不记
                        if not produced:
                            return
                        prompt = int(usage.get("prompt_tokens") or 0)
                        if prompt <= 0:
                            # 没拿到用量时，按这个账号最近成功请求的平均输入估算
                            with api_keys.db.read() as conn:
                                row = conn.execute(
                                    "SELECT AVG(prompt_tokens) AS avg_prompt FROM ("
                                    "SELECT prompt_tokens FROM usage_events WHERE account_id = ? "
                                    "AND status = 200 AND prompt_tokens > 0 ORDER BY id DESC LIMIT 20)",
                                    (record.id,),
                                ).fetchone()
                            prompt = int(row["avg_prompt"] or 0) if row else 0
                        completion = int(usage.get("completion_tokens") or 0) or (
                            len(translator.reasoning.text or "")
                            + len(translator.visible or "")
                        ) // 4
                        cached, credits = api_keys.estimate_credits(
                            record.id,
                            prompt,
                            model=payload.model,
                            completion_tokens=completion,
                        )
                        if credits > 0:
                            api_keys.attach_billing(
                                request_id,
                                cached_tokens=cached,
                                credits=credits,
                                estimated=True,
                            )
                            logger.info(
                                "estimated credits for an interrupted request: account=%s "
                                "request=%s credits=%.2f",
                                record.id,
                                request_id,
                                credits,
                            )
                    except Exception:
                        logger.debug(
                            "failed to estimate credits for an interrupted request",
                            exc_info=True,
                        )

                trae_meta = {
                    "endpoint": resolved.get("endpoint"),
                    "channel": resolved.get("channel") or resolved.get("endpoint"),
                    "transport": (
                        "web" if web else ("native" if native_used else "raw")
                    ),
                    "agent_type": resolved.get("agent_type"),
                    "config_name": resolved.get("config_name"),
                    "provider_model": resolved.get("model_name"),
                    "function": resolved.get("raw_chat_function"),
                    "max_mode": bool(resolved.get("max_mode_applied")),
                    "session_id": session_id,
                    "account_id": record.id,
                    "reasoning_effort_requested": requested_effort,
                    "reasoning_effort_applied": effective_effort,
                    "failover": attempts > 1,
                    "attempts": attempts,
                }

                async def recover_native_turn() -> bool:
                    """只出思考没发调用：同一请求里重建一轮，客户端不必手动重发。

                    续接轮引用服务端历史、只补发增量；没有可用历史时整段重放。
                    失败就保持原错误，不改变对外行为。
                    """

                    nonlocal native_turn, stream, translator
                    if not native_used or native_turn is None:
                        return False
                    logger.info(
                        "native reasoning-only turn; rebuilding once in-request"
                    )
                    try:
                        await native_billing_tracker.drop(
                            native_turn.usage_id, request_id
                        )
                    except Exception:
                        logger.debug("failed to drop billing round", exc_info=True)
                    try:
                        new_stream, new_turn = await _open_native(
                            record,
                            secrets,
                        device,
                        resolved,
                        payload,
                        conversation_key,
                        image_key,
                        effective_effort,
                        request_id,
                        protocol=(
                            "v5"
                            if getattr(native_turn, "protocol", "v3")
                            == "v5"
                            else "v3"
                        ),
                            # 上一轮的工具调用被服务端拒绝时，提醒模型改走两步调用
                            retry_note=native_v5.retry_rule(
                                getattr(native_turn, "rejected_tool_names", None)
                            ),
                            conversation_family=conversation_family,
                            rebuild=True,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "native reasoning-only recovery failed: %s", exc
                        )
                        return False
                    stream = new_stream
                    native_turn = new_turn
                    translator = build_translator()
                    return True

                async def consume_native(target: OpenAIStreamTranslator) -> None:
                    buffered, ok = await _preflight(stream)
                    if not ok:
                        raise EmptyUpstreamError(
                            "upstream returned an empty response",
                            status_code=502,
                        )
                    for event in buffered:
                        for _chunk in target.feed(event):
                            pass
                    async for event in stream:
                        for _chunk in target.feed(event):
                            pass
                    target.finalize()

                if not payload.stream:
                    try:
                        rewrites = 0
                        while True:
                            try:
                                await consume_native(translator)
                                break
                            except UpstreamError as exc:
                                # 只出思考、调用被截断/写坏：同请求重建一轮让模型重写
                                if (
                                    str(exc) not in _NATIVE_REWRITE_ERRORS
                                    or rewrites >= _NATIVE_REWRITE_ATTEMPTS
                                    or not await recover_native_turn()
                                ):
                                    raise
                                rewrites += 1
                    except UpstreamError as exc:
                        if isinstance(exc, EmptyUpstreamError):
                            last_error = exc
                            empty_retries += 1
                            if empty_retries > 1:
                                break
                            allowed_attempts = max(allowed_attempts, attempts + 1)
                            continue
                        last_error = exc
                        if getattr(exc, "code", "") == "4031" and handle_detached(
                            record, exc
                        ):
                            continue
                        credits = _credits_exhausted(exc)
                        if credits:
                            mark_credits_exhausted(record, str(exc))
                        if _should_failover_status(exc.status_code) or credits:
                            if repeated_failure(exc):
                                break
                            if await asyncio.to_thread(retry_after_auth_error, record, exc.status_code):
                                attempts -= 1
                                continue
                            # A bad model output is not the account's fault:
                            # retry elsewhere, but leave the account available.
                            if exc.account_fault and not credits:
                                note_failure(
                                    record, exc.status_code, str(exc), exc
                                )
                            continue
                        _record_usage(
                            request_id=request_id,
                            auth=auth,
                            account_id=record.id,
                            model=payload.model,
                            status=exc.status_code,
                            usage=translator.usage,
                            first_token_ms=first_token_ms,
                            started=started,
                            error=str(exc),
                        )
                        charge_failed_request()
                        raise HTTPException(
                            status_code=exc.status_code, detail=str(exc)
                        ) from exc
                    result = translator.result()
                    result["trae"] = trae_meta
                    account_router.bind(conversation_key, record.id)
                    # 记账用上游报的用量；result 里的输入已按请求规模抬高，只给客户端看
                    _record_usage(
                        request_id=request_id,
                        auth=auth,
                        account_id=record.id,
                        model=payload.model,
                        status=200,
                        usage=translator.usage,
                        first_token_ms=first_token_ms,
                        started=started,
                        source_ip=client_ip,
                        client=client_name,
                        reasoning_effort=effective_effort,
                        context_window=context_window,
                        conversation_key=conversation_key,
                        tools_used=tools_expected,
                        tool_calls=len(translator.calls),
                        # 输出额度耗尽时丢弃了残缺调用：行为不变，只落库供排查
                        truncated=translator.dropped_truncated_call,
                    )
                    if native_used and native_turn is not None:
                        # 原生工具链：每轮按会话基线差记账，后台结算。
                        # V5 报给客户端的 prompt_tokens 是单轮上下文大小，记账
                        # 要用上游实际计费的各轮输入之和。
                        await native_billing_tracker.after(
                            native_turn.usage_id,
                            request_id,
                            getattr(native_turn, "billed_prompt_tokens", 0)
                            or int(
                                (result.get("usage") or {}).get("prompt_tokens")
                                or 0
                            ),
                            reported_prompt=getattr(
                                native_turn, "reported_prompt_tokens", 0
                            )
                            or int(
                                (result.get("usage") or {}).get("prompt_tokens")
                                or 0
                            ),
                            cost_weight=_billing_weight(native_turn),
                            completion_tokens=int(
                                getattr(native_turn, "billed_completion_tokens", 0) or 0
                            ),
                            cached_tokens=int(
                                getattr(native_turn, "billed_cached_tokens", 0) or 0
                            ),
                        )
                    elif not web and billing_session_id:
                        _schedule_billing(
                            secrets.token,
                            billing_session_id,
                            request_id,
                            # 记账用上游报的用量，不用返回客户端时抬高过的输入
                            int((translator.usage or {}).get("prompt_tokens") or 0),
                            record.id,
                            int((translator.usage or {}).get("completion_tokens") or 0),
                        )
                    return JSONResponse(
                        result,
                        headers={
                            "X-Request-Id": request_id,
                            "X-Trae-Channel": (
                                "v5"
                                if native_used
                                and native_turn is not None
                                and getattr(native_turn, "protocol", "") == "v5"
                                else (
                                    "v3"
                                    if native_used and native_turn is not None
                                    else ("web" if web else "text")
                                )
                            ),
                            "X-Trae-Conversation-Id": public_conversation_id,
                            "X-Trae-After-Compaction": (
                                "1"
                                if native_used
                                and native_turn is not None
                                and getattr(native_turn, "after_compaction", False)
                                else "0"
                            ),
                        },
                    )

                try:
                    buffered, ok = await _preflight(stream)
                except UpstreamError as exc:
                    last_error = exc
                    if getattr(exc, "code", "") == "4031" and handle_detached(
                        record, exc
                    ):
                        continue
                    credits = _credits_exhausted(exc)
                    if credits:
                        mark_credits_exhausted(record, str(exc))
                    if _should_failover_status(exc.status_code) or credits:
                        if repeated_failure(exc):
                            break
                        if await asyncio.to_thread(retry_after_auth_error, record, exc.status_code):
                            attempts -= 1
                            continue
                        # 模型/套餐类错误（如 1005）不是账号故障，别把健康账号打进冷却
                        if exc.account_fault and not credits:
                            note_failure(record, exc.status_code, str(exc), exc)
                        continue
                    _record_usage(
                        request_id=request_id,
                        auth=auth,
                        account_id=record.id,
                        model=payload.model,
                        status=exc.status_code,
                        usage=translator.usage,
                        first_token_ms=first_token_ms,
                        started=started,
                        error=str(exc),
                    )
                    raise HTTPException(
                        status_code=exc.status_code, detail=str(exc)
                    ) from exc
                if not ok:
                    last_error = EmptyUpstreamError(
                        "upstream returned an empty response",
                        status_code=502,
                    )
                    empty_retries += 1
                    if empty_retries > 1:
                        break
                    allowed_attempts = max(allowed_attempts, attempts + 1)
                    continue

                account_router.bind(conversation_key, record.id)
                keep_stream = True

                async def generator() -> AsyncIterator[str]:
                    nonlocal first_token_ms
                    status_code = 200
                    error_text = ""

                    def emit(chunks: list[str]) -> AsyncIterator[str]:
                        nonlocal first_token_ms
                        for chunk in chunks:
                            if not first_token_ms:
                                first_token_ms = int(
                                    (time.time() - started) * 1000
                                )
                            yield chunk

                    rewrites = 0
                    try:
                        for event in buffered:
                            for chunk in emit(translator.feed(event)):
                                yield chunk
                        while True:
                            try:
                                async for event in _with_heartbeat(stream):
                                    if event.get("event") == "__heartbeat__":
                                        yield ": ping\n\n"
                                        continue
                                    for chunk in emit(translator.feed(event)):
                                        yield chunk
                                for chunk in emit(translator.finalize()):
                                    yield chunk
                                return
                            except UpstreamError as exc:
                                if (
                                    rewrites < _NATIVE_REWRITE_ATTEMPTS
                                    and str(exc) in _NATIVE_REWRITE_ERRORS
                                    # 调用头已经发出去了就不能整轮重试：客户端会收到
                                    # 一个永远补不齐参数的孤立调用。
                                    and (
                                        str(exc) == _REASONING_ONLY_ERROR
                                        or not translator.opened_calls
                                    )
                                    and await recover_native_turn()
                                ):
                                    # 只出思考没调用：同一请求里重建一轮，客户端无感
                                    rewrites += 1
                                    continue
                                raise
                    except UpstreamError as exc:
                        status_code = exc.status_code
                        error_text = str(exc)
                        # 诊断：区分「上游中途掐断」和「收尾判定」——正文或
                        # 思考已经下发过就只可能是前者。
                        logger.warning(
                            "stream aborted: status=%s error=%s attempt=%d/%d "
                            "account=%s transport=%s content_chars=%d "
                            "reasoning_chars=%d calls=%d saw_done=%s",
                            status_code,
                            error_text[:200],
                            attempts,
                            allowed_attempts,
                            record.id,
                            transport_used,
                            len(translator.visible or ""),
                            len(translator.reasoning.text or ""),
                            len(translator.calls),
                            translator.saw_done,
                        )
                        if getattr(exc, "code", "") == "4031":
                            note_model_detached(record.id, payload.model)
                        if _credits_exhausted(exc):
                            # 流中途才报积分不足：当前请求已无法换号，
                            # 但立刻归零并冷却一天，下一个请求会换号。
                            mark_credits_exhausted(record, str(exc))
                        elif exc.account_fault:
                            note_failure(record, exc.status_code, str(exc), exc)
                        yield _sse(
                            {
                                "error": {
                                    "message": str(exc),
                                    "type": "upstream_error",
                                }
                            }
                        )
                        # 错误事件没有收尾标记：补一个空 delta 的终态块，
                        # 否则只认 finish_reason 的客户端会一直停在思考中。
                        yield translator.terminal()
                        yield "data: [DONE]\n\n"
                    except BaseException:
                        status_code = 499
                        error_text = "client disconnected"
                        raise
                    finally:
                        try:
                            await stream.aclose()
                        except RuntimeError:
                            # 客户端断连时生成器可能仍在跑，关闭失败交给 GC
                            pass
                        finally:
                            account_router.release(record.id)
                            _record_usage(
                                request_id=request_id,
                                auth=auth,
                                account_id=record.id,
                                model=payload.model,
                                status=status_code,
                                usage=translator.usage,
                                first_token_ms=first_token_ms,
                                started=started,
                                error=error_text,
                                source_ip=client_ip,
                                client=client_name,
                                reasoning_effort=effective_effort,
                                context_window=context_window,
                                conversation_key=conversation_key,
                                tools_used=tools_expected,
                                tool_calls=len(translator.calls),
                                truncated=translator.dropped_truncated_call,
                            )
                            if status_code != 200:
                                charge_failed_request()
                            if native_used and native_turn is not None:
                                if status_code == 200:
                                    await native_billing_tracker.after(
                                        native_turn.usage_id,
                                        request_id,
                                        getattr(
                                            native_turn, "billed_prompt_tokens", 0
                                        )
                                        or int(
                                            (translator.usage or {}).get(
                                                "prompt_tokens"
                                            )
                                            or 0
                                        ),
                                        reported_prompt=getattr(
                                            native_turn,
                                            "reported_prompt_tokens",
                                            0,
                                        )
                                        or int(
                                            (translator.usage or {}).get(
                                                "prompt_tokens"
                                            )
                                            or 0
                                        ),
                                        cost_weight=_billing_weight(native_turn),
                                        completion_tokens=int(
                                            getattr(native_turn, "billed_completion_tokens", 0)
                                            or 0
                                        ),
                                        cached_tokens=int(
                                            getattr(native_turn, "billed_cached_tokens", 0) or 0
                                        ),
                                    )
                                else:
                                    await native_billing_tracker.drop(
                                        native_turn.usage_id, request_id
                                    )
                            elif (
                                not web
                                and billing_session_id
                                and status_code == 200
                            ):
                                _schedule_billing(
                                    secrets.token,
                                    billing_session_id,
                                    request_id,
                                    int(
                                        (translator.usage or {}).get(
                                            "prompt_tokens"
                                        )
                                        or 0
                                    ),
                                    record.id,
                                    int(
                                        (translator.usage or {}).get(
                                            "completion_tokens"
                                        )
                                        or 0
                                    ),
                                )

                headers = {
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                    "X-Trae-Model": str(resolved.get("config_name") or ""),
                    "X-Trae-Provider-Model": str(
                        resolved.get("model_name") or ""
                    ),
                    "X-Trae-Max-Mode": (
                        "1" if resolved.get("max_mode_applied") else "0"
                    ),
                    "X-Trae-Session-Id": session_id,
                    "X-Trae-Account-Id": record.id,
                    "X-Trae-Failover": "1" if attempts > 1 else "0",
                    "X-Trae-Channel": (
                        "v5"
                        if native_used
                        and native_turn is not None
                        and getattr(native_turn, "protocol", "") == "v5"
                        else (
                            "v3"
                            if native_used and native_turn is not None
                            else ("web" if web else "text")
                        )
                    ),
                    "X-Trae-Conversation-Id": public_conversation_id,
                    "X-Trae-After-Compaction": (
                        "1"
                        if native_used
                        and native_turn is not None
                        and getattr(native_turn, "after_compaction", False)
                        else "0"
                    ),
                    "X-Request-Id": request_id,
                }
                return StreamingResponse(
                    generator(),
                    media_type="text/event-stream",
                    headers=headers,
                )
            finally:
                if not keep_stream:
                    if stream is not None:
                        try:
                            await stream.aclose()
                        except RuntimeError:
                            pass
                    account_router.release(record.id)

        if attempts == 0:
            detail = (
                f"model {payload.model!r} is not available; "
                "GET /v1/models lists the models this key can use"
            )
            _record_usage(
                request_id=request_id,
                auth=auth,
                account_id="",
                model=payload.model,
                status=404,
                usage=None,
                first_token_ms=0,
                started=started,
                error=detail,
            )
            raise HTTPException(status_code=404, detail=detail)
        if isinstance(last_error, UpstreamError):
            _record_usage(
                request_id=request_id,
                auth=auth,
                account_id=last_account_id,
                model=payload.model,
                status=last_error.status_code,
                usage=None,
                first_token_ms=0,
                started=started,
                error=str(last_error),
            )
            raise HTTPException(
                status_code=last_error.status_code,
                detail=str(last_error),
            ) from last_error
        if isinstance(last_error, HTTPException):
            _record_usage(
                request_id=request_id,
                auth=auth,
                account_id=last_account_id,
                model=payload.model,
                status=last_error.status_code,
                usage=None,
                first_token_ms=0,
                started=started,
                error=str(last_error.detail),
            )
            raise last_error
        detail = (
            f"all accounts failed: {last_error}"
            if last_error is not None
            else "all accounts failed"
        )
        _record_usage(
            request_id=request_id,
            auth=auth,
            account_id=last_account_id,
            model=payload.model,
            status=503,
            usage=None,
            first_token_ms=0,
            started=started,
            error=detail,
        )
        raise HTTPException(status_code=503, detail=detail)

    def _anthropic_error(status_code: int, message: str) -> JSONResponse:
        return JSONResponse(
            status_code=status_code,
            content=anthropic_routes.error_payload(status_code, message),
        )

    @router.post("/v1/messages")
    async def anthropic_messages(request: Request) -> Any:
        """Anthropic Messages API：翻译请求后复用 chat_completions 主链路。"""

        try:
            body = await request.json()
        except ValueError:
            return _anthropic_error(400, "invalid JSON body")
        if not isinstance(body, Mapping):
            return _anthropic_error(400, "invalid JSON body")
        if not _int_limit(body.get("max_tokens")):
            # Anthropic 规范里 max_tokens 必填；缺省时直接拒绝，
            # 否则客户端会拿到一份“没被限制”的长回答。
            return _anthropic_error(400, "max_tokens is required")
        try:
            auth = authorize(request)
            request.state.trae_endpoint = "/v1/messages"
            payload = ChatRequest(**anthropic_routes.to_chat_request(body))
            response = await chat_completions(payload, request, auth)
        except ValidationError as exc:
            first = (exc.errors() or [{}])[0]
            return _anthropic_error(
                400, f"invalid request: {first.get('msg') or exc}"
            )
        except HTTPException as exc:
            return _anthropic_error(exc.status_code, str(exc.detail))
        return await anthropic_routes.adapt_response(
            response,
            str(payload.model),
            max_tokens=_int_limit(body.get("max_tokens")),
        )

    @router.post("/v1/messages/count_tokens")
    async def anthropic_count_tokens(request: Request) -> Any:
        """本地估算 token 数，不建上游会话。"""

        try:
            authorize(request)
        except HTTPException as exc:
            return _anthropic_error(exc.status_code, str(exc.detail))
        try:
            body = await request.json()
        except ValueError:
            return _anthropic_error(400, "invalid JSON body")
        if not isinstance(body, Mapping):
            return _anthropic_error(400, "invalid JSON body")
        return {"input_tokens": anthropic_routes.estimate_tokens(body)}

    def _responses_error(status_code: int, message: str) -> JSONResponse:
        return JSONResponse(
            status_code=status_code,
            content=responses_routes.error_payload(status_code, message),
        )

    @router.post("/v1/responses")
    async def responses(request: Request) -> Any:
        """OpenAI Responses API：翻译请求后复用 chat_completions 主链路。"""

        try:
            body = await request.json()
        except ValueError:
            return _responses_error(400, "invalid JSON body")
        if not isinstance(body, Mapping):
            return _responses_error(400, "invalid JSON body")
        previous_id = str(body.get("previous_response_id") or "")
        delta_messages: list[dict[str, Any]] = []
        try:
            auth = authorize(request)
            request.state.trae_endpoint = "/v1/responses"
            fields = responses_routes.to_chat_request(body)
            delta_messages = list(fields["messages"])
            if previous_id:
                history = responses_routes.HISTORY.get(
                    previous_id, auth.key_id or auth.name
                )
                if not history:
                    return _responses_error(
                        400, f"previous response {previous_id!r} not found"
                    )
                # 客户端可能同时把完整历史放进 input，交给 merge_history
                # 去掉重复前缀，避免 token 翻倍；本轮只把新增部分写入缓存。
                merged = responses_routes.merge_history(history, delta_messages)
                delta_messages = merged[len(history) :]
                fields["messages"] = merged
            payload = ChatRequest(**fields)
            response = await chat_completions(payload, request, auth)
        except ValidationError as exc:
            first = (exc.errors() or [{}])[0]
            return _responses_error(
                400, f"invalid request: {first.get('msg') or exc}"
            )
        except HTTPException as exc:
            return _responses_error(exc.status_code, str(exc.detail))
        return await responses_routes.adapt_response(
            response,
            str(payload.model),
            delta_messages=delta_messages,
            store=body.get("store") is not False,
            previous_response_id=previous_id,
            custom_tools=responses_routes.custom_tool_names(body),
            parallel_tool_calls=body.get("parallel_tool_calls") is not False,
            max_output_tokens=_int_limit(body.get("max_output_tokens") or body.get("max_tokens")),
            api_key_id=auth.key_id or auth.name,
        )

    @router.get("/v1/responses/{response_id}")
    async def responses_retrieve(response_id: str, request: Request) -> Any:
        """回查已保存的响应；只在本进程缓存有效期内可用。"""

        try:
            auth = authorize(request)
        except HTTPException as exc:
            return _responses_error(exc.status_code, str(exc.detail))
        stored = responses_routes.HISTORY.response(
            response_id, auth.key_id or auth.name
        )
        if stored is None:
            return _responses_error(404, f"response {response_id!r} not found")
        return JSONResponse(content=stored)

    # ---------- 公开图片/视频生成接口 ----------

    def _media_service() -> Any:
        if media is None:
            raise HTTPException(status_code=503, detail="media service unavailable")
        return media

    def _require_media_scope(auth: ApiAuth) -> None:
        if auth.static or auth.allows("chat") or auth.allows("media"):
            return
        raise HTTPException(status_code=403, detail="api key scope denied")

    def _save_image_reference(value: str) -> str:
        parsed = ide_upload.parse_data_url(value)
        if not parsed:
            raise HTTPException(
                status_code=400,
                detail="reference image must be data:image/...;base64",
            )
        _, raw = parsed
        try:
            info = _media_service().save_upload("image", raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return str(info["id"])

    def _save_video_reference(value: str) -> str:
        if not value.startswith("data:"):
            raise HTTPException(
                status_code=400,
                detail="reference video must be data:video/...;base64",
            )
        header, _, payload = value[5:].partition(",")
        if ";base64" not in header:
            raise HTTPException(
                status_code=400,
                detail="reference video must be data:video/...;base64",
            )
        mime = header.split(";", 1)[0].strip().lower()
        if not mime.startswith("video/"):
            raise HTTPException(
                status_code=400,
                detail="reference video must be data:video/...;base64",
            )
        try:
            raw = base64.b64decode(payload, validate=False)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail="invalid reference video") from exc
        try:
            info = _media_service().save_upload("video", raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return str(info["id"])

    def _public_base(request: Request) -> str:
        configured = str(getattr(config, "public_base_url", "") or "").strip()
        if configured:
            return configured.rstrip("/")
        return str(request.base_url).rstrip("/")

    def _media_signature(job_id: str, expires: int) -> str:
        secret = getattr(config, "master_key", b"") or b""
        if isinstance(secret, str):
            secret = secret.encode("utf-8")
        message = f"{job_id}:{expires}".encode("utf-8")
        return hmac.new(secret, message, hashlib.sha256).hexdigest()

    def _media_token(job_id: str, ttl: int = 3600) -> str:
        expires = int(time.time()) + ttl
        return f"{expires}.{_media_signature(job_id, expires)}"

    def _media_token_valid(job_id: str, token: str) -> bool:
        try:
            expires_raw, signature = token.split(".", 1)
            expires = int(expires_raw)
        except (ValueError, AttributeError):
            return False
        if expires < int(time.time()):
            return False
        return hmac.compare_digest(
            signature, _media_signature(job_id, expires)
        )

    def _media_url(request: Request, job_id: str, poster: bool = False) -> str:
        suffix = "/poster" if poster else ""
        token = _media_token(job_id)
        return f"{_public_base(request)}/v1/media/{job_id}{suffix}?token={token}"

    def _job_url(request: Request, job_id: str) -> str:
        return f"{_public_base(request)}/v1/videos/generations/{job_id}"

    def _owned_job(job_id: str, auth: ApiAuth) -> dict[str, Any]:
        job = _media_service().store.owned(job_id, auth.key_id)
        if job is None:
            raise HTTPException(status_code=404, detail="media job not found")
        return job

    async def _wait_image(job_id: str, timeout: float = 180.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            job = _media_service().store.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="media job not found")
            if job["status"] in {"succeeded", "failed"}:
                return job
            if time.monotonic() >= deadline:
                raise HTTPException(status_code=504, detail="image generation timed out")
            await asyncio.sleep(0.25)

    def _image_data(request: Request, job: dict[str, Any], fmt: str) -> dict[str, Any]:
        if fmt == "url":
            return {"url": _media_url(request, job["id"])}
        if fmt == "b64_json":
            path = _media_service().media_path(job["id"])
            if path is None:
                raise HTTPException(status_code=404, detail="generated image not found")
            return {
                "b64_json": base64.b64encode(path.read_bytes()).decode("ascii")
            }
        raise HTTPException(
            status_code=400, detail="response_format must be url or b64_json"
        )

    def _image_payload(
        request: Request, job: dict[str, Any], fmt: str
    ) -> dict[str, Any]:
        if job["status"] != "succeeded":
            raise HTTPException(
                status_code=502, detail=job.get("error") or "image generation failed"
            )
        return {
            "created": int(job.get("created_at") or 0),
            "data": [_image_data(request, job, fmt)],
            "model": job.get("model") or media_gen.IMAGE_MODEL,
        }

    def _video_payload(request: Request, job: dict[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": job["id"],
            "object": "video.generation",
            "model": job.get("model") or media_gen.VIDEO_MODEL,
            "status": job["status"],
            "created": int(job.get("created_at") or 0),
            "status_url": _job_url(request, job["id"]),
        }
        if job["status"] == "succeeded":
            payload["url"] = _media_url(request, job["id"])
            path = _media_service().media_path(job["id"], poster=True)
            if path is not None:
                payload["poster_url"] = _media_url(request, job["id"], poster=True)
        elif job["status"] == "failed":
            payload["error"] = job.get("error") or "video generation failed"
        return payload

    def _media_type(path: Any) -> str:
        suffix = getattr(path, "suffix", "").lower()
        if suffix == ".mp4":
            return "video/mp4"
        if suffix == ".png":
            return "image/png"
        if suffix == ".webp":
            return "image/webp"
        if suffix == ".gif":
            return "image/gif"
        return "image/jpeg"

    def _public_media_job(
        job_id: str, request: Request, token: str
    ) -> dict[str, Any]:
        if token and _media_token_valid(job_id, token):
            job = _media_service().store.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="media job not found")
            return job
        auth = authorize(request)
        _require_media_scope(auth)
        return _owned_job(job_id, auth)

    @router.post("/v1/images/generations")
    async def image_generations(
        body: ImageGenerationRequest, request: Request
    ) -> Any:
        auth = authorize(request)
        _require_media_scope(auth)
        prompt = body.prompt.strip()
        if not prompt:
            raise HTTPException(status_code=400, detail="prompt is required")
        if len(prompt) > 4000:
            raise HTTPException(status_code=400, detail="prompt is too long")
        if int(body.n) != 1:
            raise HTTPException(status_code=400, detail="n must be 1")
        response_format = (body.response_format or "url").strip().lower()
        if response_format not in {"url", "b64_json"}:
            raise HTTPException(
                status_code=400, detail="response_format must be url or b64_json"
            )
        size = media_gen.normalize_image_size(
            body.size or media_gen.IMAGE_STANDARD_SIZE
        )
        size_error = media_gen.image_size_error(size)
        if size_error:
            raise HTTPException(status_code=400, detail=size_error)
        references = ([body.image] if body.image else []) + list(
            body.reference_images
        )
        if len(references) > media_gen.MAX_IMAGE_REFS:
            raise HTTPException(status_code=400, detail="too many reference images")
        if size == media_gen.IMAGE_STANDARD_SIZE and (
            body.watermark or references
        ):
            raise HTTPException(
                status_code=400,
                detail="watermark and reference images require a high-resolution size",
            )
        idempotency_key = request.headers.get("idempotency-key", "").strip()
        if idempotency_key:
            existing = _media_service().store.find_idempotent(
                "image", idempotency_key, auth.key_id
            )
            if existing is not None:
                return _image_payload(
                    request, await _wait_image(existing["id"]), response_format
                )
        reference_ids = [_save_image_reference(item) for item in references]
        try:
            job = _media_service().start_image(
                prompt,
                size,
                watermark=body.watermark,
                reference_ids=reference_ids,
                api_key_id=auth.key_id,
                idempotency_key=idempotency_key,
            )
        except RuntimeError as exc:
            code = 503 if "没有可用账号" in str(exc) else 400
            raise HTTPException(status_code=code, detail=str(exc)) from exc
        api_keys.record_usage(auth.key_id)
        job = await _wait_image(job["id"])
        return _image_payload(request, job, response_format)

    @router.post("/v1/videos/generations", status_code=202)
    async def video_generations(
        body: VideoGenerationRequest, request: Request
    ) -> Any:
        auth = authorize(request)
        _require_media_scope(auth)
        prompt = body.prompt.strip()
        if not prompt:
            raise HTTPException(status_code=400, detail="prompt is required")
        if len(prompt) > 4000:
            raise HTTPException(status_code=400, detail="prompt is too long")
        resolution = body.resolution.strip()
        ratio = body.ratio.strip()
        if resolution not in media_gen.VIDEO_RESOLUTIONS:
            raise HTTPException(status_code=400, detail="unsupported resolution")
        if ratio not in media_gen.VIDEO_RATIOS:
            raise HTTPException(status_code=400, detail="unsupported ratio")
        if int(body.duration) not in media_gen.VIDEO_DURATIONS:
            raise HTTPException(status_code=400, detail="unsupported duration")
        if len(body.reference_images) > media_gen.MAX_VIDEO_REFS:
            raise HTTPException(status_code=400, detail="too many reference images")
        idempotency_key = request.headers.get("idempotency-key", "").strip()
        if idempotency_key:
            existing = _media_service().store.find_idempotent(
                "video", idempotency_key, auth.key_id
            )
            if existing is not None:
                return _video_payload(request, existing)
        image_ids = [
            _save_image_reference(item) for item in body.reference_images
        ]
        video_id = (
            _save_video_reference(body.reference_video)
            if body.reference_video
            else ""
        )
        try:
            job = _media_service().start_video(
                prompt,
                resolution,
                ratio,
                int(body.duration),
                watermark=body.watermark,
                image_ids=image_ids,
                video_id=video_id,
                api_key_id=auth.key_id,
                idempotency_key=idempotency_key,
            )
        except RuntimeError as exc:
            code = 503 if "没有可用账号" in str(exc) else 400
            raise HTTPException(status_code=code, detail=str(exc)) from exc
        api_keys.record_usage(auth.key_id)
        return _video_payload(request, job)

    @router.get("/v1/videos/generations/{job_id}")
    async def video_generation_status(job_id: str, request: Request) -> Any:
        auth = authorize(request)
        _require_media_scope(auth)
        return _video_payload(request, _owned_job(job_id, auth))

    @router.post("/v1/videos/generations/{job_id}/cancel")
    async def video_generation_cancel(job_id: str, request: Request) -> Any:
        auth = authorize(request)
        _require_media_scope(auth)
        _owned_job(job_id, auth)
        job = _media_service().cancel(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="media job not found")
        return _video_payload(request, job)

    @router.post("/v1/videos/generations/{job_id}/retry", status_code=202)
    async def video_generation_retry(job_id: str, request: Request) -> Any:
        auth = authorize(request)
        _require_media_scope(auth)
        _owned_job(job_id, auth)
        try:
            created = _media_service().retry(job_id)
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        api_keys.record_usage(auth.key_id)
        return _video_payload(request, created)

    @router.get("/v1/media/{job_id}")
    def public_media(job_id: str, request: Request, token: str = "") -> Any:
        job = _public_media_job(job_id, request, token)
        path = _media_service().media_path(job["id"])
        if path is None:
            raise HTTPException(status_code=404, detail="generated media not found")
        return FileResponse(
            path,
            media_type=_media_type(path),
            headers={"Cache-Control": "private, max-age=3600"},
        )

    @router.get("/v1/media/{job_id}/poster")
    def public_media_poster(job_id: str, request: Request, token: str = "") -> Any:
        job = _public_media_job(job_id, request, token)
        path = _media_service().media_path(job["id"], poster=True)
        if path is None:
            raise HTTPException(status_code=404, detail="poster not found")
        return FileResponse(
            path,
            media_type=_media_type(path),
            headers={"Cache-Control": "private, max-age=3600"},
        )

    return router
