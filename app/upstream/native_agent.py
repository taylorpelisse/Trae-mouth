"""Trae 原生 agent 通道（/api/agent/v3）。

网关用它把下游 OpenAI ``tools`` 注入成 MCP 工具，直接拿上游原生
``tool_call``；比在提示词里塞工具定义可靠。请求体用 masticate
（AES-256-GCM）加密，无需 X-Helios/X-Medusa。上游限制同一账号的
发起频率，所以每个账号的请求起点在 :func:`gate` 里串行限速。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Iterable, Mapping, Optional

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .catalog import channel_version_code, ide_headers
from .ide_chat import (
    FILE_BLOCK_TYPES,
    VIDEO_BLOCK_TYPES,
    UpstreamError,
    attachment_text,
    image_block_url,
)

logger = logging.getLogger(__name__)

# Trae 3.4.25 harness.dll 内置的 masticate 主密钥。客户端大版本升级后
# 密钥可能轮换，用环境变量覆盖即可，不必重新打包。
DEFAULT_MASTER_KEY_HEX = (
    "6195f24ca4d430f8a4833de7db8dac37d148a084e7464a351ffa68585c16b955"
)

CREATE_PATH = "/api/agent/v3/create_agent_task"
COMMIT_PATH = "/api/agent/v3/commit_toolcall_result"
# 官方客户端在已有会话里发新消息前后的两步：先问服务端缺哪些历史，
# 轮次结束后告知哪些 history_id 已收到。
QUERY_HISTORY_PATH = "/api/agent/v3/query_history_state"
SYNC_HISTORY_PATH = "/api/agent/v3/sync_history_state"

# 模型调了客户端没有声明的上游内置工具时，网关替客户端回灌这条结果，让
# 模型改走客户端提供的工具或直接回答。不加提示词，只在工具结果里说明。
UNSUPPORTED_TOOL_RESULT = (
    "This tool is not available in this session: the client provides no "
    "implementation for it. Do not call it again. Use only the tools offered "
    "by the client, or answer the user directly."
)
# 同一个下游请求里最多代答几轮；超过就把调用照旧交给客户端。
MAX_AUTO_ROUNDS = 2
MCP_SERVER = "local"
VIEW_IMAGE_NAME = "view_image"
MCP_TOOL_PREFIX = "mcp_local_"

EXTRA_HEADERS = {
    "x-harness": "1",
    "x-agent-host-type": "0",
    "package-type": "stable_cn",
    "x-user-region": "CN",
    "x-lgw-req-sdk-type": "3",
    "x-lscbd-aid": "787976",
    "x-lscbd-platform": "windows",
    "x-ss-dp": "787976",
    "x-ahanet-timeout": "86400",
    "x-bridge-transport": "http",
}

EXTRA_CONFIG = {
    "disable_parallel_agent": False,
    "enable_todo_list": True,
    "enable_core_memory": False,
    "enable_init_command_user_config": False,
    "enable_chat_memory_user_config": True,
    "enable_cloud_memory_client_config": False,
    "disable_exit_plan_mode_tool": True,
    "hooks_configured": False,
    "enable_ask_user_question_tool_user_config": True,
}

_SAFE_NAME = re.compile(r"[^0-9A-Za-z_-]")


class NativeUnavailable(Exception):
    """原生通道整体不可用（路由/参数不兼容），可以退回文本工具通道。

    ``deterministic`` 表示重试也是同样结果（参数不兼容、路由不支持、4001）:
    调用方可以按账号与模型短时间记住，省掉每个请求都先失败一次的代价。
    """

    def __init__(self, message: str = "", *, deterministic: bool = False) -> None:
        super().__init__(message)
        self.deterministic = deterministic


@dataclass
class NativeTurn:
    conversation_id: str = ""
    # 账单接口按任务 session_id 统计；不走服务端历史时它等于 conversation_id
    session_id: str = ""
    task_id: str = ""
    agent_run_id: str = ""
    request_seq: int = 1
    pending: list[dict[str, Any]] = field(default_factory=list)
    # 服务端历史：本轮 SSE 里 history 事件给出的 history_id，按出现顺序
    history_ids: list[str] = field(default_factory=list)
    missing_history: bool = False
    completed: bool = False

    @property
    def usage_id(self) -> str:
        """查账单用的 id。"""
        return self.session_id or self.conversation_id


# ---------------------------------------------------------------------------
# masticate

def master_key() -> bytes:
    raw = os.environ.get("TRAE_MOUTH_NATIVE_MASTER_KEY", "").strip()
    return bytes.fromhex(raw or DEFAULT_MASTER_KEY_HEX)


def _mask_key(master: bytes, pin: bytes) -> bytes:
    buf = bytearray(master)
    for idx in range(8):
        buf[idx] ^= pin[idx]
    return bytes(buf)


def encrypt_body(plain: bytes, *, pin: bytes, at: int) -> str:
    nonce = os.urandom(12)
    sealed = AESGCM(_mask_key(master_key(), pin)).encrypt(
        nonce, plain, str(at).encode("ascii")
    )
    return base64.b64encode(nonce + sealed).decode("ascii")


# ---------------------------------------------------------------------------
# 请求体

def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, Mapping):
                text = part.get("text")
                block_type = str(part.get("type") or "").lower()
                if isinstance(text, str):
                    parts.append(text)
                elif block_type in {"image_url", "image", "input_image"}:
                    # 图片单独作为引用提交，正文不留占位，保持上下文是纯文字
                    continue
                elif block_type in FILE_BLOCK_TYPES or block_type in VIDEO_BLOCK_TYPES:
                    # 附件、视频没有可用的引用字段，改为带上去能读的文本内容
                    parts.append(attachment_text(part))
                else:
                    parts.append(json.dumps(part, ensure_ascii=False))
        return "\n".join(parts)
    if isinstance(content, Mapping):
        return json.dumps(content, ensure_ascii=False)
    return "" if content is None else str(content)


def _arguments_text(arguments: Any) -> str:
    if isinstance(arguments, str):
        return arguments
    return json.dumps(arguments or {}, ensure_ascii=False, separators=(",", ":"))


def last_user_content(messages: Iterable[Mapping[str, Any]]) -> Any:
    """取最后一条用户消息的 content；没有用户消息时返回 None。"""

    content: Any = None
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        if str(message.get("role") or "user").lower() == "user":
            content = message.get("content")
    return content


def _content_has_images(content: Any) -> bool:
    if not isinstance(content, list):
        return False
    return any(
        isinstance(part, Mapping)
        and str(part.get("type") or "").lower()
        in {"image_url", "image", "input_image"}
        for part in content
    )


def _tail_user_indexes(items: list[Mapping[str, Any]]) -> list[int]:
    """尾部连续用户消息的下标；遇到 assistant / tool / system 即停。

    只有紧贴请求末尾的用户消息才是本轮输入。隔了一轮回答的旧图属于历史，
    再挂成本轮附件会让模型把它当成刚发来的图（v0.8.x 修过同一问题）。
    """

    indexes: list[int] = []
    for position in range(len(items) - 1, -1, -1):
        if str(items[position].get("role") or "").lower() != "user":
            break
        indexes.append(position)
    indexes.reverse()
    return indexes


def last_user_image(
    messages: Iterable[Mapping[str, Any]],
) -> tuple[int, Any]:
    """本轮附带的图片：尾部用户块里最近一条带图消息，返回 (下标, content)。

    客户端常把图片和问题拆成两条用户消息，所以尾部整块都要看；中间隔了
    assistant / tool 的更早图片属于历史，不能当本轮附件。没有时返回
    ``(-1, None)``。
    """

    items = [message for message in messages if isinstance(message, Mapping)]
    for position in reversed(_tail_user_indexes(items)):
        if _content_has_images(items[position].get("content")):
            return position, items[position].get("content")
    return -1, None


# 重放时工具结果里的图片单独作为本轮附件，正文只留引用文字。
TOOL_IMAGE_PLACEHOLDER = "[工具结果图片 #{index}，已作为本轮附件]"
TOOL_IMAGE_BROKEN = "[工具结果图片，加载失败]"


def _current_tool_indexes(items: list[Mapping[str, Any]]) -> list[int]:
    """本轮工具结果的下标：最后一条 assistant 之后的 tool / function 消息。

    更早的工具结果属于历史，重挂会把旧截图当成本轮附件，也会重复上传。
    """

    last_assistant = -1
    for index, message in enumerate(items):
        if str(message.get("role") or "").lower() == "assistant":
            last_assistant = index
    return [
        index
        for index in range(last_assistant + 1, len(items))
        if str(items[index].get("role") or "").lower() in {"tool", "function"}
    ]


def tool_image_urls(messages: Iterable[Mapping[str, Any]]) -> list[str]:
    """按出现顺序收集本轮工具结果里的图片地址，同一地址只算一次。"""

    items = [message for message in messages if isinstance(message, Mapping)]
    urls: list[str] = []
    for index in _current_tool_indexes(items):
        content = items[index].get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, Mapping):
                continue
            url = image_block_url(part)
            if url and url not in urls:
                urls.append(url)
    return urls


def mark_tool_images(
    messages: Iterable[Mapping[str, Any]], uploaded: Mapping[str, str]
) -> list[Mapping[str, Any]]:
    """把本轮工具结果里的图片块换成引用文字，不再丢图也不留 base64。

    ``uploaded`` 是「地址 → 上游引用编号」，空串表示上传失败。编号按
    附件提交顺序分配，正文引用与附件一一对应。只处理本轮工具结果，
    历史工具消息原样返回。
    """

    order = {url: index + 1 for index, url in enumerate(uploaded)}
    items = [message for message in messages if isinstance(message, Mapping)]
    current = set(_current_tool_indexes(items))
    result: list[Mapping[str, Any]] = []
    for index, message in enumerate(items):
        if index not in current:
            result.append(message)
            continue
        content = message.get("content")
        if not isinstance(content, list):
            result.append(message)
            continue
        blocks: list[Any] = []
        changed = False
        for part in content:
            url = image_block_url(part) if isinstance(part, Mapping) else ""
            if not url:
                blocks.append(part)
                continue
            changed = True
            index = order.get(url, 0)
            blocks.append(
                {
                    "type": "text",
                    "text": (
                        TOOL_IMAGE_PLACEHOLDER.format(index=index)
                        if uploaded.get(url)
                        else TOOL_IMAGE_BROKEN
                    ),
                }
            )
        if not changed:
            result.append(message)
            continue
        copy = dict(message)
        copy["content"] = blocks
        result.append(copy)
    return result


def _text_with_image_refs(
    content: Any, refs: "list[dict[str, Any]]", cursor: list[int]
) -> str:
    """渲染历史消息时把图片块换成 [历史图片 #n]，供模型按需查看。"""

    if not isinstance(content, list):
        return _text_of(content)
    parts: list[str] = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
            continue
        if not isinstance(part, Mapping):
            continue
        block_type = str(part.get("type") or "").lower()
        if block_type in {"image_url", "image", "input_image"}:
            if cursor[0] < len(refs):
                seq = refs[cursor[0]]["seq"]
                cursor[0] += 1
                parts.append(f"[历史图片 #{seq}]")
            else:
                parts.append("[历史图片（已省略）]")
            continue
        text = part.get("text")
        if isinstance(text, str):
            parts.append(text)
        elif block_type in FILE_BLOCK_TYPES or block_type in VIDEO_BLOCK_TYPES:
            parts.append(attachment_text(part))
        else:
            parts.append(json.dumps(part, ensure_ascii=False))
    return "\n".join(parts)


def render_messages(
    messages: Iterable[Mapping[str, Any]],
    limit: int = 0,
    image_refs: Optional[list[dict[str, Any]]] = None,
    stats: Optional[dict[str, Any]] = None,
    attached_image_index: int = -1,
) -> str:
    """把 OpenAI 消息渲染成一段纯文本对话记录。

    原生会话在首轮由上游建档，后续工具结果用 commit 续接；只有状态丢失
    （换号、清理、重启）时才回退成这种无状态重放。

    本轮附带的图片（``attached_image_index`` 那条用户消息）随任务提交，
    正文不再留占位；更早的图片保留 ``[历史图片 #n]`` 引用，模型需要时
    调用 view_image 让网关回灌图片内容。
    """

    items = [message for message in messages if isinstance(message, Mapping)]
    last_user = -1
    for index, message in enumerate(items):
        if str(message.get("role") or "user").lower() == "user":
            last_user = index
    refs = list(image_refs or [])
    cursor = [0]
    blocks: list[str] = []
    for index, message in enumerate(items):
        role = str(message.get("role") or "user").lower()
        if role == "user" and index not in {last_user, attached_image_index}:
            text = _text_with_image_refs(message.get("content"), refs, cursor)
        else:
            text = _text_of(message.get("content"))
        if role == "tool":
            call_id = str(message.get("tool_call_id") or "unknown")
            # 标明这是已经执行完的结果：无状态重放时模型容易把历史结果当成
            # 本轮待办，重新发起同一调用，导致写文件、跑命令被执行两次。
            blocks.append(
                f"[tool result for {call_id} | the client already executed "
                f"this call; the result is final and must not be re-run]\n{text}"
            )
            continue
        if role == "assistant":
            calls = message.get("tool_calls")
            if isinstance(calls, list) and calls:
                rendered: list[str] = []
                for call in calls:
                    if not isinstance(call, Mapping):
                        continue
                    function = call.get("function")
                    if not isinstance(function, Mapping):
                        function = call
                    rendered.append(
                        f"{function.get('name') or 'tool'}"
                        f"({_arguments_text(function.get('arguments'))})"
                    )
                blocks.append("[assistant tool calls]\n" + "\n".join(rendered))
                if not text:
                    continue
            blocks.append(f"[assistant]\n{text}")
            continue
        blocks.append(f"[{role}]\n{text}")
    kept = [block for block in blocks if block.strip()]
    joined = "\n\n".join(kept)
    before = len(joined)
    truncated = False
    if limit > 0 and before > limit:
        joined = _truncate_blocks(kept, limit, stats)
        truncated = True
    if stats is not None:
        # 诊断用：裁剪前后的字符数，调用方据此记录是哪类会话在硬撑。
        stats.update({"before": before, "after": len(joined), "truncated": truncated})
    return joined


# 单个块被裁时保留头尾并用这行标明省略量。工具结果、调用记录和用户消息
# 都走同一条规则：整块丢弃会把上下文吃光的风险更大（实测出现过 415 万
# 字符裁成 4 千），留头尾加提示至少让模型知道内容被截断。
_OMIT_TEMPLATE = "\n...[omitted {omitted} chars of this message]...\n"


def _clip_block(block: str, room: int) -> str:
    """把一个超预算的块裁成头尾两段，中间写明省略了多少字符。"""

    if room <= len(_OMIT_TEMPLATE.format(omitted=0)) + 64:
        return ""
    inner = room - 24
    head_len = int(inner * 0.7)
    tail_len = inner - head_len
    if len(block) <= room:
        return block
    omitted = len(block) - head_len - tail_len
    return (
        block[:head_len]
        + _OMIT_TEMPLATE.format(omitted=max(0, omitted))
        + block[-tail_len:]
    )


def _truncate_blocks(
    blocks: list[str], limit: int, stats: Optional[dict[str, Any]] = None
) -> str:
    """按整块保留头尾；单块超过预算时裁成头尾两段，不再整块丢弃。"""

    marker = "...[history truncated]..."
    head_budget = limit // 4
    head: list[str] = []
    used = 0
    for block in blocks:
        cost = len(block) + 2
        if used + cost > head_budget and head:
            break
        # 首块超过整个预算时不在头部硬塞，交给尾部按剩余空间裁剪，
        # 否则它会把预算吃满，尾部一条都留不下。
        if cost > limit:
            break
        head.append(block)
        used += cost
    head_chars = len("\n\n".join(head))
    tail_budget = max(0, limit - head_chars - len(marker) - 4)
    tail: list[str] = []
    used = 0
    clipped = 0
    for block in reversed(blocks[len(head) :]):
        cost = len(block) + 2
        if used + cost <= tail_budget:
            tail.append(block)
            used += cost
            continue
        room = tail_budget - used
        # 最后一条是本轮输入，必须留下：放不下就裁头尾，不能整条丢掉。
        piece = _clip_block(block, room)
        if piece:
            tail.append(piece)
            clipped += 1
        break
    tail.reverse()
    if stats is not None:
        stats.update(
            {
                "kept_blocks": len(head) + len(tail),
                "dropped_blocks": max(
                    0, len(blocks) - len(head) - len(tail)
                ),
                "clipped_blocks": clipped,
            }
        )
    joined = "\n\n".join(head + [marker] + tail)
    if len(joined) > limit and tail:
        # 块间分隔符也占预算，超出的部分从最老的尾块让出，不丢最新那一问
        excess = len(joined) - limit
        oldest = tail[0]
        if len(oldest) > excess + 32:
            tail[0] = oldest[: len(oldest) - excess - 16] + "…"
        else:
            tail = tail[1:]
        joined = "\n\n".join(head + [marker] + tail)
    return joined


def tool_payload(tools: Any, tool_choice: Any = None) -> tuple[list[dict], dict[str, str]]:
    """把 OpenAI 工具定义转成 mcp_tool_list 的 tools 项。

    返回 ``(tools, back_map)``；``back_map`` 把 ``mcp_local_<safe>`` 映射回
    客户端声明的原名。
    """

    forced = ""
    if isinstance(tool_choice, Mapping):
        function = tool_choice.get("function")
        if isinstance(function, Mapping):
            forced = str(function.get("name") or "")
        else:
            forced = str(tool_choice.get("name") or "")

    entries: list[dict[str, Any]] = []
    back: dict[str, str] = {}
    used: set[str] = set()
    for definition in tools or []:
        if not isinstance(definition, Mapping):
            continue
        function = definition.get("function")
        if not isinstance(function, Mapping):
            function = definition
        name = str(function.get("name") or "").strip()
        if not name or (forced and name != forced):
            continue
        safe = _SAFE_NAME.sub("_", name).strip("_") or "tool"
        base = safe
        index = 2
        while safe in used:
            safe = f"{base}_{index}"
            index += 1
        used.add(safe)
        schema = function.get("parameters")
        if not isinstance(schema, Mapping):
            schema = {"type": "object", "properties": {}}
        entries.append(
            {
                "name": safe,
                "description": str(function.get("description") or ""),
                "input_schema": json.dumps(schema, ensure_ascii=False),
            }
        )
        back[MCP_TOOL_PREFIX + safe] = name
    return entries, back


# 上游内置的子代理工具名；它们不是下游声明的工具，直接转发会让客户端
# 报未知工具，必须映射回客户端自己的子代理工具。
BUILTIN_SUBAGENT_CALLS = {"Task", "run_agent", "spawn_agent"}

_SUBAGENT_TOOL_NAMES = {
    "agent",
    "task",
    "run_agent",
    "spawn_agent",
    "delegate_task",
    "subagent",
    "sub_task",
}
_SUBAGENT_PARAMS = {"subagent_type", "agent_type"}
# 后台子代理会立刻返回、后续靠 inbox/SendMessage 推进，网关的 commit 续接
# 接不住这种时序，统一按前台执行。
_ASYNC_SUBAGENT_FIELDS = {"run_in_background", "is_async"}


@dataclass
class SubagentTarget:
    """下游声明里最像子代理的那个工具，用来接住上游内置 Task 的调用。"""

    name: str
    params: set[str] = field(default_factory=set)


def subagent_target(
    tools: Any, back_map: Mapping[str, str]
) -> Optional[SubagentTarget]:
    """挑出客户端声明的子代理工具；没有就返回 None。

    判定顺序：名字命中常见子代理名 > 参数里有 ``subagent_type``。
    ``Agent`` / ``Task`` 这类典型名字优先于其它候选。
    """

    declared = set(back_map.values())
    best: Optional[tuple[int, SubagentTarget]] = None
    for definition in tools or []:
        if not isinstance(definition, Mapping):
            continue
        function = definition.get("function")
        if not isinstance(function, Mapping):
            function = definition
        name = str(function.get("name") or "").strip()
        if not name or name not in declared:
            continue
        parameters = function.get("parameters")
        properties = (
            parameters.get("properties") if isinstance(parameters, Mapping) else {}
        )
        params = (
            {str(key) for key in properties}
            if isinstance(properties, Mapping)
            else set()
        )
        lowered = name.lower()
        if lowered in {"agent", "task"}:
            score = 2
        elif lowered in _SUBAGENT_TOOL_NAMES or params & _SUBAGENT_PARAMS:
            score = 1
        else:
            continue
        if best is None or score > best[0]:
            best = (score, SubagentTarget(name=name, params=params))
    return best[1] if best else None


def _merge_patch_fields(
    state: dict[str, Any], fragment: str
) -> dict[str, Any]:
    """合并内置子代理的参数补丁。

    上游把 ``Task`` 的参数按字段分片下发：新字段直接写入，重复字段按增量
    拼接；如果新值以旧值开头（累计快照），直接覆盖。
    """

    try:
        patch = json.loads(fragment)
    except ValueError:
        return state
    if not isinstance(patch, Mapping):
        return state
    for key, value in patch.items():
        name = str(key)
        if name not in state:
            state[name] = value
            continue
        current = state[name]
        if isinstance(current, str) and isinstance(value, str):
            if value.startswith(current):
                state[name] = value
            elif current.startswith(value):
                continue
            else:
                state[name] += value
        else:
            state[name] = value
    return state


def _subagent_arguments(
    patch: Mapping[str, Any], target: SubagentTarget
) -> str:
    """把内置 Task 的参数改写成客户端声明的子代理参数。"""

    mapped: dict[str, Any] = {}
    for key, value in patch.items():
        name = str(key)
        if name in _ASYNC_SUBAGENT_FIELDS:
            if value not in (False, None, 0, "", "false", "False"):
                logger.warning(
                    "dropping async subagent flag %s=%r; running in foreground",
                    name,
                    value,
                )
            continue
        if name == "query" and ("prompt" in target.params or not target.params):
            name = "prompt"
        if target.params and name not in target.params:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        mapped[name] = value
    return json.dumps(mapped, ensure_ascii=False, separators=(",", ":"))


def prompt_rules(tool_choice: Any, parallel: Any, entries: list[dict]) -> str:
    rules: list[str] = []
    if tool_choice == "required" and entries:
        rules.append("本轮必须调用至少一个可用工具，不要直接给出最终答案。")
    if parallel is False:
        rules.append("每轮只调用一个工具。")
    return ("\n\n" + "\n".join(rules)) if rules else ""


def build_create_body(
    resolved: Mapping[str, Any],
    config: Any,
    device: Any,
    *,
    conversation_id: str,
    prompt: str,
    entries: list[dict],
    effort: str = "",
    image_ids: Optional[list[str]] = None,
    session_id: str = "",
    history_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    # 与请求头一致：版本跟随全局设置，不读账号设备档案。
    ide_version = getattr(config, "ide_version", "") or "3.4.30"
    # 官方客户端：conversation_id 整个会话不变，session_id 每个任务新建，
    # user_input.id 等于 session_id。不走服务端历史时两者沿用同一个值。
    session_id = session_id or conversation_id
    # 官方客户端的图片写法是先上传拿编号，消息里只留 image_id
    messages: list[dict[str, Any]] = [{"type": "text", "text_content": prompt}]
    for image_id in image_ids or []:
        if image_id:
            messages.append({"type": "image", "image_id": image_id})
    body: dict[str, Any] = {
        "conversation_id": conversation_id,
        "session_id": session_id,
        "agent_type": "solo_agent",
        "model_name": str(resolved.get("config_name") or ""),
        "config_name": str(resolved.get("config_name") or ""),
        "reasoning_effort_level": effort or "medium",
        "user_input": {
            "id": session_id,
            "messages": messages,
            "query": json.dumps(
                [{"type": "text", "data": {"content": prompt}}], ensure_ascii=False
            ),
        },
        "available_tool_list": [],
        "extra": {"auth_token": ""},
        "user_id": "",
        "device_id": "",
        "access_type": 0,
        "session_type": "side_chat",
        "permission_profile_id": "full_access",
        "ide_version": ide_version,
        "config_source": int(resolved.get("config_source") or 1),
        "agent_version": "v3",
        "history_id_list": list(history_ids or []),
        "render_context": {
            "variables": json.dumps({"input": prompt}, ensure_ascii=False),
            "references": {},
            "reference": {},
        },
        "mcp_tool_list": (
            [
                {
                    "server_name": MCP_SERVER,
                    "description": "trae-mouth client tools",
                    "tools": entries,
                }
            ]
            if entries
            else []
        ),
        "mcp_tool_name": (
            {MCP_SERVER: [entry["name"] for entry in entries]} if entries else {}
        ),
        "extra_config": dict(EXTRA_CONFIG),
        "skill_list": [],
        "skill_list_changed": False,
        "is_custom_model": False,
        "provider": "",
        "request_seq": 1,
        "mode_type": 2,
        "custom_subagent_info": {},
        "enable_decouple_model_extra_config": True,
        "history_message_limit": 1000,
        "function": "solo_agent",
        "raw_rules": [],
        "mcp_folder_base_path": "",
        "client_context": {},
        "active_document": {},
        "is_solo_mode": False,
        "connector_list": [],
        "available_plugins": [],
        "feishu_authorization_service_mode": "",
        "biz_context": {"window_type": "IDE"},
        "server_history_cache_limit": 1000,
    }
    return body


def tool_result_payload(content: Any, is_error: bool = False) -> str:
    return json.dumps(
        {
            "content": [{"type": "text", "text": _text_of(content)}],
            "is_error": bool(is_error),
        },
        ensure_ascii=False,
    )


def view_image_entry() -> dict[str, Any]:
    """网关自己处理的历史图片查看工具。"""

    return {
        "name": VIEW_IMAGE_NAME,
        "description": (
            "查看对话历史里的图片。参数 index 取自正文中的 [历史图片 #n]，"
            "只在需要确认历史图片内容时调用。"
        ),
        "input_schema": json.dumps(
            {
                "type": "object",
                "properties": {"index": {"type": "integer"}},
                "required": ["index"],
            },
            ensure_ascii=False,
        ),
    }


# 回灌通道（commit_toolcall_result）里，上游只保留单条工具结果的前约 2 万字符，
# 超出的部分静默丢弃、没有任何标记。实测 20,000 字符能看到末尾，20,800 起看不到，
# 计费也封顶在约 1.3 万 token。与其让上游在任意位置硬切，不如网关先按「头 + 尾 +
# 明确标记」截断：模型知道内容不全，可以用更小的范围分段重读。总量留出余量，
# 保证标记本身不会被上游二次切掉。
TOOL_RESULT_LIMIT = 19000
TOOL_RESULT_HEAD = 13500
TOOL_RESULT_TAIL = 5000


def clip_tool_result(text: str) -> str:
    """单条工具结果超过回灌通道上限时的截断，保留头尾并说明省略了多少。"""

    if len(text) <= TOOL_RESULT_LIMIT:
        return text
    head = text[:TOOL_RESULT_HEAD]
    tail = text[-TOOL_RESULT_TAIL:]
    omitted = len(text) - len(head) - len(tail)
    marker = (
        f"\n\n...[工具结果过长，中间已省略 {omitted} 字符（原文共 {len(text)} 字符）。"
        f"上面是开头，下面是结尾；需要中间内容时请用更小的范围（如偏移、行号、"
        f"更精确的过滤条件）分段重新获取，不要假设上面就是全部]...\n\n"
    )
    return head + marker + tail


def build_commit_body(
    *,
    conversation_id: str,
    task_id: str,
    request_seq: int,
    pending: list[Mapping[str, Any]],
    contents: Mapping[str, Any],
    user_id: str,
    device_id: str,
    failed: Iterable[str] = (),
    images: Optional[Mapping[str, list[dict[str, Any]]]] = None,
) -> dict[str, Any]:
    failed_ids = {str(item) for item in failed}
    results: list[dict[str, Any]] = []
    for item in pending:
        call_id = str(item.get("id") or "")
        is_error = call_id in failed_ids
        # 超过上游保留上限时自己先截断，别让上游静默切掉后半段
        text = clip_tool_result(_text_of(contents.get(call_id, "")))
        result = {
            "toolcall_id": call_id,
            "toolcall_name": str(item.get("name") or ""),
            "toolcall_resp": tool_result_payload(text, is_error=is_error),
            "toolcall_status": "failed" if is_error else "success",
            "is_truncated": False,
            "agent_run_id": str(item.get("agent_run_id") or ""),
        }
        attached = (images or {}).get(call_id)
        if attached:
            result["images"] = list(attached)
        results.append(result)
    return {
        "conversation_id": conversation_id,
        "task_id": task_id,
        "toolcall_results": results,
        "user_id": user_id,
        "device_id": device_id,
        "access_type": 0,
        "permission_profile_id": "full_access",
        "request_seq": int(request_seq),
        "biz_context": {"window_type": "IDE"},
    }


# ---------------------------------------------------------------------------
# HTTP / SSE

def _headers(config: Any, token: str, user_id: str, device: Any, pin: str, at: int) -> dict[str, str]:
    # 请求体走的是 solo_agent（function / agent_type 都是 solo_agent），
    # 版本码必须按 solo 通道取；X-Ide-Function 仍保持 chat_v3（实测必需）。
    headers = ide_headers(
        config, token, user_id, device, "chat_v3", channel="solo_agent"
    )
    # HTTP 头大小写不敏感，同一个 dict 里用不同大小写放同名头，httpx 会原样发成
    # 多条互相矛盾的重复头（版本头、User-Agent、Accept、Request-Id 都踩过）。
    # 统一压成小写键再覆盖，保证每种头只出现一次。
    merged: dict[str, str] = {key.lower(): value for key, value in headers.items()}
    merged.update({key.lower(): value for key, value in EXTRA_HEADERS.items()})
    merged["x-app-version"] = str(getattr(config, "ide_version", "") or "3.4.30")
    version_code = channel_version_code(config, channel="solo_agent")
    if version_code:
        merged["x-app-version-code"] = version_code
    merged["user-agent"] = "TraeClient/TTNet"
    merged["accept"] = "text/event-stream"
    merged["connection"] = "keep-alive"
    merged["x-request-id"] = "req_" + uuid.uuid4().hex
    merged["x-custom-trace-id"] = uuid.uuid4().hex
    merged["x-request-pin"] = pin
    merged["x-requested-at"] = str(at)
    return merged


def _urls(config: Any, path: str) -> list[str]:
    hosts: list[str] = []
    for host in (
        str(getattr(config, "model_gateway", "") or "").rstrip("/"),
        str(getattr(config, "usage_api_host", "") or "").rstrip("/"),
    ):
        if host and host not in hosts:
            hosts.append(host)
    return [host + path for host in hosts]


async def _iter_sse(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    event = ""
    async for raw_line in response.aiter_lines():
        line = raw_line.strip()
        if not line or line.startswith(":"):
            continue
        if line.startswith("event:"):
            event = line[6:].strip()
            continue
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            yield {"event": "done", "data": {}}
            return
        try:
            data = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        yield {"event": event or str(data.get("event") or ""), "data": data}
        event = ""


def _is_rate_limited(event: Mapping[str, Any]) -> bool:
    if event.get("event") != "error":
        return False
    data = event.get("data") if isinstance(event.get("data"), Mapping) else {}
    return str(data.get("code") or "") == "4011"


def retry_count(config: Any) -> int:
    """原生通道瞬时失败的重试次数；0 表示一次失败就回退。"""

    try:
        value = int(getattr(config, "native_retries", 3) or 0)
    except (TypeError, ValueError):
        value = 3
    return max(0, min(10, value))


def _retry_delay(attempt: int) -> float:
    """传输层重试间隔：0.5s、1s、2s、4s，最多 4 秒。"""

    return min(4.0, 0.5 * (2 ** attempt))


# 压缩后新会话保留的最近原文：条数与字符上限，防止把刚压缩掉的量又塞回去
SUMMARY_TAIL_MESSAGES = 8
SUMMARY_TAIL_CHARS = 20000
SUMMARY_MAX_CHARS = 12000
SUMMARY_INSTRUCTION = (
    "请把以上对话压缩成要点，供后续继续同一个任务使用，按四段输出：\n"
    "1. 任务目标；\n"
    "2. 已完成与关键结论；\n"
    "3. 未完成 / 待办；\n"
    "4. 重要的文件、命令与参数。\n"
    "只输出要点，不要客套，不要复述原文。"
)


def render_summary_prompt(
    summary: str,
    messages: Iterable[Mapping[str, Any]],
    image_refs: Optional[list[dict[str, Any]]] = None,
    attached_image_index: int = -1,
) -> str:
    """压缩后的首轮输入：摘要 + 最近几轮原文。"""

    items = [message for message in messages if isinstance(message, Mapping)]
    tail = items[-SUMMARY_TAIL_MESSAGES:]
    # 原下标按截取后的尾巴重新对齐；被截掉的图不在本轮附件里
    offset = len(items) - len(tail)
    local_index = (
        attached_image_index - offset if attached_image_index >= offset else -1
    )
    recent = render_messages(
        tail,
        SUMMARY_TAIL_CHARS,
        image_refs=image_refs,
        attached_image_index=local_index,
    )
    return f"[上下文摘要]\n{summary}\n\n[最近的对话]\n{recent}"


async def summarize_history(
    config: Any,
    token: str,
    user_id: str,
    device: Any,
    resolved: Mapping[str, Any],
    state: NativeHistory,
    *,
    transport: Any = None,
    client: Optional[httpx.AsyncClient] = None,
) -> str:
    """在原会话里让模型把历史压缩成要点。

    用 ``history_id_list`` 引用已有历史，不重发正文；请求本身不带工具，避免
    模型改去发起调用。失败返回空串，由调用方退回硬截断。
    """

    body = build_create_body(
        resolved,
        config,
        device,
        conversation_id=state.conversation_id,
        prompt=SUMMARY_INSTRUCTION,
        entries=[],
        session_id=uuid.uuid4().hex[:24],
        history_ids=list(state.history_ids),
    )
    text: list[str] = []
    reasoning: list[str] = []
    async for event in stream_native(
        config,
        token,
        user_id,
        device,
        body,
        CREATE_PATH,
        transport=transport,
        client=client,
    ):
        name = str(event.get("event") or "")
        data = event.get("data") if isinstance(event.get("data"), Mapping) else {}
        if name in {"turn_completion", "done", "workflow_finish", "error"}:
            break
        # 上游原始事件名不统一（thought/message/content），按字段取正文更稳
        fragment = data.get("thought") or data.get("content") or data.get("text")
        if isinstance(fragment, str) and fragment:
            text.append(fragment)
            continue
        reasoning_fragment = data.get("reasoning_content")
        if isinstance(reasoning_fragment, str) and reasoning_fragment:
            reasoning.append(reasoning_fragment)
    summary = ("".join(text).strip() or "".join(reasoning).strip())
    return summary[:SUMMARY_MAX_CHARS]


async def stream_native(
    config: Any,
    token: str,
    user_id: str,
    device: Any,
    body: Mapping[str, Any],
    path: str,
    *,
    transport: Any = None,
    client: Optional[httpx.AsyncClient] = None,
) -> AsyncIterator[dict[str, Any]]:
    """发送原生请求并逐事件产出。

    连接失败、5xx 与 4011 突发限流属于瞬时故障，按 native_retries 重试；
    400、4001、endpoint not found 这类是参数或路由不兼容，重试也是同样
    结果，直接抛给调用方回退文本通道。重试只发生在还没产出任何事件时，
    因此不会重复生成。
    """

    timeout = httpx.Timeout(connect=30.0, read=600.0, write=30.0, pool=30.0)
    owned = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=timeout, transport=transport)
    urls = _urls(config, path)
    # 只在新建任务时重试：续接轮（commit）重复提交可能让上游重复处理
    # 同一批工具结果，宁可回退也不重放。0 表示一次失败就回退。
    retries = retry_count(config) if path == CREATE_PATH else 0
    response: Optional[httpx.Response] = None
    try:
        for attempt in range(retries + 1):
            at = int(time.time())
            pin_bytes = os.urandom(8)
            pin = pin_bytes.hex()
            plain = json.dumps(
                body, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            encrypted = encrypt_body(plain, pin=pin_bytes, at=at)
            headers = _headers(config, token, user_id, device, pin, at)
            response = None
            failure = ""
            # 主地址声明不支持这个接口：属于路由不兼容，重试同样是 404
            route_missing = False
            for index, url in enumerate(urls):
                request = client.build_request(
                    "POST", url, headers=headers, content=encrypted.encode("ascii")
                )
                try:
                    candidate = await client.send(request, stream=True)
                except (httpx.HTTPError, OSError) as exc:
                    # 连接层失败：换下一个地址试；都失败时由外层按次数重试
                    failure = f"native request failed: {exc}"
                    continue
                if candidate.status_code < 400:
                    response = candidate
                    failure = ""
                    break
                status = candidate.status_code
                detail = (await candidate.aread()).decode("utf-8", "replace")[:400]
                await candidate.aclose()
                if index == 0 and status in {404, 405, 410, 501}:
                    # 主地址不支持这个接口，换备用地址再试
                    route_missing = True
                    failure = f"native HTTP {status}: {detail}"
                    continue
                if status in {401, 403, 429}:
                    raise UpstreamError(
                        f"native HTTP {status}: {detail}", status_code=status
                    )
                if status == 400 or status in {404, 405, 410, 501}:
                    # 参数或路由不兼容：重试也是同样结果
                    if status == 400:
                        # 400 最常见的原因就是 masticate 主密钥被上游轮换或签名不匹配，
                        # 单独打一条可检索的告警，免得只能靠人工翻日志。
                        logger.warning(
                            "native masticate suspect: path=%s status=%s detail=%s",
                            path,
                            status,
                            detail[:200],
                        )
                    raise NativeUnavailable(
                        f"native HTTP {status}: {detail}", deterministic=True
                    )
                if status >= 500:
                    # 网关临时故障，按次数重试
                    failure = f"native HTTP {status}: {detail}"
                    break
                raise NativeUnavailable(
                    f"native HTTP {status}: {detail}", deterministic=True
                )
            if response is None:
                if route_missing:
                    raise NativeUnavailable(
                        failure or "native endpoint not found", deterministic=True
                    )
                if attempt >= retries:
                    raise NativeUnavailable(failure or "native endpoint not found")
                logger.info(
                    "native transient failure (%s); retry %d/%d",
                    failure or "no endpoint",
                    attempt + 1,
                    retries,
                )
                # 0.5s、1s、2s…，最多 4 秒
                await asyncio.sleep(_retry_delay(attempt))
                continue

            iterator = _iter_sse(response)
            buffered: list[dict[str, Any]] = []
            rate_limited = False
            for _ in range(3):
                try:
                    event = await iterator.__anext__()
                except StopAsyncIteration:
                    break
                buffered.append(event)
                if _is_rate_limited(event):
                    rate_limited = True
                    break
            # 4011 是突发限流，等 8 秒只重试一次：继续等下去只会让下游更久。
            # 重试次数设为 0 时同样不重试。
            if rate_limited and attempt < min(retries, 1):
                await response.aclose()
                response = None
                logger.info(
                    "native burst rate limit hit; retrying in 8s (%d/%d)",
                    attempt + 1,
                    min(retries, 1),
                )
                await asyncio.sleep(8)
                continue
            for event in buffered:
                yield event
            async for event in iterator:
                yield event
            return
    finally:
        if response is not None:
            await response.aclose()
        if owned:
            await client.aclose()


async def call_json(
    config: Any,
    token: str,
    user_id: str,
    device: Any,
    body: Mapping[str, Any],
    path: str,
    *,
    transport: Any = None,
    client: Optional[httpx.AsyncClient] = None,
    timeout: float = 10.0,
) -> Optional[dict[str, Any]]:
    """发一个加密的 JSON 请求并解析 JSON 响应；任何失败都返回 None。

    只用于 query/sync_history_state 这类辅助接口：它们不可用时调用方
    退回整段历史重放，不影响主链路，所以不抛异常。
    """

    owned = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=timeout, transport=transport)
    try:
        at = int(time.time())
        pin_bytes = os.urandom(8)
        plain = json.dumps(
            body, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        encrypted = encrypt_body(plain, pin=pin_bytes, at=at)
        headers = _headers(config, token, user_id, device, pin_bytes.hex(), at)
        headers["Accept"] = "application/json"
        for index, url in enumerate(_urls(config, path)):
            try:
                response = await client.post(
                    url, headers=headers, content=encrypted.encode("ascii")
                )
            except (httpx.HTTPError, OSError) as exc:
                logger.debug("native %s failed: %s", path, exc)
                return None
            if response.status_code < 400:
                try:
                    data = json.loads(response.content.decode("utf-8", "replace"))
                except ValueError:
                    return None
                return data if isinstance(data, dict) else None
            if index == 0 and response.status_code in {404, 405, 410, 501}:
                continue
            logger.debug("native %s HTTP %s", path, response.status_code)
            if response.status_code == 400:
                logger.warning(
                    "native masticate suspect: path=%s status=%s",
                    path,
                    response.status_code,
                )
            return None
        return None
    finally:
        if owned:
            await client.aclose()


async def query_history(
    config: Any,
    token: str,
    user_id: str,
    device: Any,
    history_ids: Iterable[str],
    *,
    transport: Any = None,
    client: Optional[httpx.AsyncClient] = None,
) -> Optional[list[str]]:
    """问服务端这些 history_id 缺哪些；接口不可用或响应异常时返回 None。"""

    ids = [str(item) for item in history_ids if item]
    if not ids:
        return []
    data = await call_json(
        config,
        token,
        user_id,
        device,
        {"history_id_list": ids},
        QUERY_HISTORY_PATH,
        transport=transport,
        client=client,
    )
    if data is None or "missing" not in data:
        return None
    missing = data.get("missing")
    if missing is None:
        return []
    if not isinstance(missing, list):
        return None
    return list(missing)


async def ack_history(
    config: Any,
    token: str,
    user_id: str,
    device: Any,
    history_ids: Iterable[str],
    *,
    transport: Any = None,
) -> None:
    """轮次结束后告知服务端这些 history_id 已收到，与官方客户端一致。"""

    ids = [str(item) for item in history_ids if item]
    if not ids:
        return
    data = await call_json(
        config,
        token,
        user_id,
        device,
        {"received": ids, "deleted": [], "missing": []},
        SYNC_HISTORY_PATH,
        transport=transport,
    )
    logger.debug("native sync_history_state: %s", data)


def schedule_ack(
    config: Any,
    token: str,
    user_id: str,
    device: Any,
    history_ids: Iterable[str],
    *,
    transport: Any = None,
) -> None:
    """后台发 sync_history_state；不能拖慢响应，失败只记日志。"""

    ids = [str(item) for item in history_ids if item]
    if not ids:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(
        ack_history(config, token, user_id, device, ids, transport=transport)
    )
    task.add_done_callback(_log_task_result)


def _log_task_result(task: "asyncio.Task[Any]") -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.debug("native sync_history_state task failed: %s", exc)


# ---------------------------------------------------------------------------
# 事件适配：原生事件 → OpenAIStreamTranslator 认得的形状

def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _is_json_object(text: str) -> bool:
    """参数快照是否已经是完整的 JSON 对象（下发调用头的前提）。"""

    if not text:
        return False
    try:
        value = json.loads(text)
    except ValueError:
        return False
    return isinstance(value, Mapping)


def _merge_fragment(previous: str, fragment: str) -> str:
    if not previous:
        return fragment
    if fragment.startswith(previous):
        return fragment
    if previous.startswith(fragment):
        return previous
    # 上游多数时候发累计快照（"{}" → 完整参数），但分片也可能不是合法
    # JSON。能单独解析的新片段直接替换，否则按增量拼接。
    if _is_json(fragment):
        return fragment
    return previous + fragment


MCP_RUNNER_NAMES = {"run_mcp", "mcp_run", "use_mcp_tool", "call_mcp_tool"}


def client_call(
    name: str, arguments: str, back_map: Mapping[str, str]
) -> tuple[str, str]:
    """把原生工具名还原成客户端声明的工具。

    不同模型写法不同：有的直接返回 ``mcp_local_<tool>``，DeepSeek 则统一
    返回 ``run_mcp``，真实工具名和参数包在 arguments 里。
    """

    native_name = str(name or "")
    arguments = arguments or "{}"
    if native_name in MCP_RUNNER_NAMES:
        try:
            payload = json.loads(arguments)
        except ValueError:
            payload = None
        if isinstance(payload, Mapping):
            inner = str(payload.get("tool_name") or "")
            if inner.startswith(MCP_TOOL_PREFIX):
                inner = inner[len(MCP_TOOL_PREFIX) :]
            server = str(payload.get("server_name") or "")
            if inner and server in {"", MCP_SERVER}:
                mapped = back_map.get(
                    MCP_TOOL_PREFIX + inner, back_map.get(inner, inner)
                )
                inner_args = payload.get("args")
                if not isinstance(inner_args, (Mapping, list)):
                    inner_args = {}
                return mapped, json.dumps(
                    inner_args, ensure_ascii=False, separators=(",", ":")
                )
    if native_name.startswith(MCP_TOOL_PREFIX):
        stripped = native_name[len(MCP_TOOL_PREFIX) :]
        return back_map.get(native_name, back_map.get(stripped, stripped)), arguments
    return back_map.get(native_name, native_name), arguments


# 半截参数里的工具名：``run_mcp`` 的真实工具名在 arguments 中，通常很早就
# 出现。只匹配未转义的引号，避免把命令字符串里的同名文本当成字段。
_PARTIAL_TOOL_NAME = re.compile(r'"tool_name"\s*:\s*"([^"\\]{1,120})"')
_PARTIAL_SERVER_NAME = re.compile(r'"server_name"\s*:\s*"([^"\\]{0,40})"')


def partial_client_tool(
    tool_name: str,
    arguments: str,
    back_map: Mapping[str, str],
) -> str:
    """从还没写完的参数里解析出客户端工具名；解析不到时返回空串。

    ``run_mcp`` 这类包裹工具的真实工具名在参数里，等参数成为合法 JSON
    才能解析的话，长参数工具在整个生成期间都不会出现调用头。这里只取
    已经写出来的 ``tool_name`` 字段，用来提前下发调用头。
    """

    if tool_name not in MCP_RUNNER_NAMES:
        client_name, _arguments = client_call(tool_name, "{}", back_map)
        return client_name
    if not arguments:
        return ""
    server = _PARTIAL_SERVER_NAME.search(arguments)
    if server is not None and server.group(1) not in {"", MCP_SERVER}:
        return ""
    found = _PARTIAL_TOOL_NAME.search(arguments)
    if found is None:
        return ""
    inner = found.group(1)
    if inner.startswith(MCP_TOOL_PREFIX):
        inner = inner[len(MCP_TOOL_PREFIX) :]
    if not inner:
        return ""
    return back_map.get(MCP_TOOL_PREFIX + inner, back_map.get(inner, ""))


def _is_client_tool(
    name: Any,
    back_map: Mapping[str, str],
    subagent: Optional["SubagentTarget"],
    arguments: Any = "{}",
) -> bool:
    """这个上游工具名背后有没有客户端实现。

    内置 ``Task`` 在客户端声明了子代理工具时会被映射过去，算有实现。
    ``run_mcp`` 这类包装的真实工具名在参数里，必须带上调用自己的参数判定。
    """

    native_name = str(name or "")
    if subagent is not None and native_name in BUILTIN_SUBAGENT_CALLS:
        return True
    client_name, _arguments = client_call(
        native_name, str(arguments or "{}"), back_map
    )
    return client_name in set(back_map.values()) or client_name in set(back_map)


def unsupported_calls(
    turn: NativeTurn,
    back_map: Mapping[str, str],
    subagent: Optional["SubagentTarget"] = None,
) -> list[dict[str, Any]]:
    """本轮待回灌的调用是否全是没有客户端实现的工具；是则返回这些调用。

    只有「全部」才代答。和客户端工具混在一起时，只提交一部分结果上游会
    怎么处理没有验证过，照旧全部交给客户端。
    """

    pending = [dict(item) for item in (turn.pending or []) if item.get("name")]
    if not pending or not turn.completed or not turn.task_id:
        return []
    for item in pending:
        if _is_client_tool(
            item.get("name"), back_map, subagent, item.get("arguments")
        ):
            return []
    return pending


async def adapt(
    events: AsyncIterator[dict[str, Any]],
    turn: NativeTurn,
    back_map: Mapping[str, str],
    subagent: Optional[SubagentTarget] = None,
    *,
    early_header: bool = True,
) -> AsyncIterator[dict[str, Any]]:
    """把原生事件转成翻译层认得的形状。

    ``early_header`` 打开后，工具名一确定就先下发调用头：参数生成期间
    客户端至少能看到「正在调用哪个工具」，不再整段空白。包裹工具
    （``run_mcp``）的真实工具名从半截参数里提取，同样能提前发头；
    参数本身仍等整轮结束一起下发。
    """

    calls: dict[str, dict[str, Any]] = {}
    started: set[str] = set()

    def flush() -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in calls.values():
            if not item.get("name"):
                continue
            if item.get("patch") is not None and subagent is not None:
                # 内置 Task 的参数是逐字段补丁，直接透传会让客户端拿到残缺
                # 参数；在这里拼好并换成客户端声明的子代理工具。
                client_name = subagent.name
                client_arguments = _subagent_arguments(item["patch"], subagent)
            else:
                if (
                    subagent is None
                    and str(item["name"]) in BUILTIN_SUBAGENT_CALLS
                ):
                    logger.warning(
                        "upstream called built-in subagent %s but the client "
                        "declared no subagent tool",
                        item["name"],
                    )
                client_name, client_arguments = client_call(
                    str(item["name"]), str(item.get("arguments") or "{}"), back_map
                )
            out.append(
                {
                    "event": "tool_call",
                    "data": {
                        "tool_calls": [
                            {
                                "id": item["id"],
                                "function": {
                                    "name": client_name,
                                    "arguments": client_arguments,
                                },
                            }
                        ]
                    },
                }
            )
        turn.pending = [
            dict(item) for item in calls.values() if item.get("name")
        ]
        return out

    seen_events: set[str] = set()
    async for event in events:
        name = str(event.get("event") or "")
        data = event.get("data")
        if not isinstance(data, Mapping):
            continue
        if name not in seen_events:
            seen_events.add(name)
            logger.debug(
                "native event: %s keys=%s",
                name,
                sorted(str(key) for key in data.keys())[:12],
            )
        if name == "model_config":
            extra = data.get("model_extra_config")
            extra = extra if isinstance(extra, Mapping) else {}
            logger.info(
                "native model_config: %s",
                json.dumps(
                    {
                        key: extra.get(key)
                        for key in (
                            "context_window_nudge_on_tool_result_threshold_ratio",
                            "context_window_nudge_on_user_input_threshold_ratio",
                            "v3_compaction_token_limit_ratio",
                            "compaction_strategy_by_trigger",
                            "enable_force_compress_by_history_length",
                        )
                    },
                    ensure_ascii=False,
                ),
            )
        if name in {"context_usage", "required_context", "obtain_context"}:
            logger.debug(
                "native %s: %s",
                name,
                json.dumps(data, ensure_ascii=False)[:1000],
            )
        if name == "history":
            inner = data.get("history_data")
            source = inner if isinstance(inner, Mapping) else data
            compacted = bool(
                source.get("summarized_above") or source.get("micro_compacted")
            )
            summary = json.dumps(
                {
                    key: source.get(key)
                    for key in (
                        "history_id",
                        "summarized_above",
                        "micro_compacted",
                        "token_usage",
                    )
                    if key in source
                },
                ensure_ascii=False,
            )
            # 正常轮次降为 DEBUG，只有上游压缩时才打 INFO，避免长会话刷日志
            if compacted:
                logger.info("native history compacted: %s", summary)
            else:
                logger.debug("native history: %s", summary)
        if name in {"request_wait_in_queue", "queue_continue"}:
            # 排队通知透传给预检层：它决定是继续等还是按「上游繁忙」换号，
            # 不能当未知事件丢掉，更不能因此把账号打进冷却。
            yield event
            continue
        if name == "error":
            code = str(data.get("code") or "")
            message = str(data.get("message") or data.get("error") or "").strip()
            if not message:
                message = f"native error {code}".strip()
            # 诊断：码和原文都要进日志，否则只剩一句「native error 4031」判不了因。
            logger.warning(
                "native upstream error: code=%s message=%s", code, message[:300]
            )
            lowered = message.lower()
            request_side = code in {"400", "4001", "4023"} or any(
                marker in lowered
                for marker in (
                    "param is invalid",
                    "invalid parameter",
                    "invalidparameter",
                    "model is unknown",
                    "config item is empty",
                    "failed to select model",
                    "model service is unavailable",
                )
            )
            if request_side:
                # 参数/模型配置问题：原生通道走不通，回退文本通道，
                # 不换号、不冷却。
                raise NativeUnavailable(
                    f"native request rejected: {message}", deterministic=True
                )
            if code in {"9090", "991210"}:
                # 上游繁忙/可重试：换号即可，账号本身没问题，不冷却。
                raise UpstreamError(
                    message, status_code=503, account_fault=False
                )
            # 非账号故障：模型服务(3003)、签名(9102)、自定义模型(400006-8)、
            # 内部错误(995000)、模型/套餐不可用(1005)，以及不带 message 的 4031。
            raise UpstreamError(
                message,
                status_code=502,
                account_fault=error_is_account_fault(code, message),
                code=code,
            )
        if name == "task_created":
            turn.task_id = str(data.get("task_id") or turn.task_id)
            turn.agent_run_id = str(data.get("agent_run_id") or turn.agent_run_id)
            continue
        if name == "history":
            # 服务端历史条目：每条消息（用户输入、模型输出、工具结果）一个
            # history_id；下一轮只发新消息时靠这些 ID 引用历史。
            inner = data.get("history_data")
            source = inner if isinstance(inner, Mapping) else data
            history_id = str(source.get("history_id") or "").strip()
            if history_id and history_id not in turn.history_ids:
                turn.history_ids.append(history_id)
            continue
        if name == "missing_history":
            # 服务端发现引用的历史它没有。官方客户端会补齐后重试原请求；
            # 这里只标记，调用方据此丢弃本地历史状态，下一轮退回整段重放。
            turn.missing_history = True
            logger.warning("native upstream reported missing history")
            continue
        if name == "tool_call":
            call_id = str(data.get("toolcall_id") or "")
            if not call_id:
                continue
            item = calls.setdefault(
                call_id,
                {
                    "id": call_id,
                    "name": "",
                    "arguments": "",
                    "agent_run_id": turn.agent_run_id,
                },
            )
            if data.get("tool_name"):
                item["name"] = str(data.get("tool_name"))
            tool_name = str(item.get("name") or "")
            builtin_subagent = bool(subagent) and tool_name in BUILTIN_SUBAGENT_CALLS
            fragment = data.get("arguments")
            if isinstance(fragment, str) and fragment:
                if builtin_subagent:
                    item["patch"] = _merge_patch_fields(
                        item.get("patch") or {}, fragment
                    )
                else:
                    item["arguments"] = _merge_fragment(
                        str(item.get("arguments") or ""), fragment
                    )
            turn.pending = [dict(value) for value in calls.values()]
            # 参数是累计快照（可能是 "{}" 再覆盖成完整值），逐字增量下发会在
            # 客户端拼出错乱 JSON，所以参数仍留到 flush 时整段发出。调用头默认
            # 只在快照已是合法 JSON 对象时才发：参数被截断时下游会丢弃这条调用，
            # 提前发的头会让客户端拿着空参数去执行工具。内置子代理的参数是
            # 分片补丁，patch 中途不完整，同样不提前发头。没有客户端实现的
            # 内置工具也不发：这条调用可能由网关代答，不会交到客户端手里。
            #
            # early_header 打开后放宽为「工具名一确定就发头」：参数生成期间
            # 客户端至少能看到正在调用哪个工具，不再整段空白。包裹工具
            # （run_mcp 之类）先从半截参数里取真实工具名，取到就提前发头。
            resolved = partial_client_tool(
                tool_name, str(item.get("arguments") or ""), back_map
            )
            if (
                call_id not in started
                and resolved
                and not builtin_subagent
                and _is_client_tool(resolved, back_map, subagent)
                and (_is_json_object(str(item.get("arguments") or "")) or early_header)
            ):
                started.add(call_id)
                yield {
                    "event": "tool_call_start",
                    "data": {"tool_call": {"id": call_id, "name": resolved}},
                }
            continue
        if name == "thought":
            reasoning = data.get("reasoning_content")
            fragment = data.get("thought") or data.get("content") or data.get("text")
            if isinstance(reasoning, str) and reasoning:
                yield {"event": "reasoning_delta", "data": {"delta": reasoning}}
            elif isinstance(fragment, str) and fragment:
                # 原生 agent 的可见回答也走 thought，reasoning_content 为空。
                yield {"event": "text_delta", "data": {"delta": fragment}}
            continue
        if name in {"text_delta", "reasoning_delta"}:
            yield event
            continue
        if name == "output":
            yield event
            continue
        if name == "token_usage":
            usage = data.get("usage") if isinstance(data.get("usage"), Mapping) else data
            yield {"event": "token_usage", "data": {"usage": usage}}
            continue
        if name in {"task_completion", "chat_done"}:
            for call in flush():
                yield call
            turn.completed = True
            yield {"event": "turn_completion", "data": data}
            continue
        if name in {"done", "turn_completion", "workflow_finish"}:
            for call in flush():
                yield call
            turn.completed = True
            yield event
            continue

    for call in flush():
        yield call


# ---------------------------------------------------------------------------
# 会话状态

@dataclass
class NativeSession:
    conversation_key: str = ""
    conversation_id: str = ""
    task_id: str = ""
    agent_run_id: str = ""
    account_id: str = ""
    request_seq: int = 1
    pending: list[dict[str, Any]] = field(default_factory=list)
    updated_at: int = 0


class NativeSessionStore:
    """工具轮次之间的原生任务状态；只保存有未回灌工具调用的会话。

    同一个 conversation_key 下可能有多个上游会话（并行分支），按
    conversation_id 分行保存；取用时挑与本次工具结果匹配的那一条。
    """

    # 每个 key 最多留几条分支状态，超出的按最后更新时间淘汰
    SLOT_LIMIT = 6

    def __init__(self, db: Any) -> None:
        self.db = db

    def _row(self, row: Any) -> NativeSession:
        try:
            pending = json.loads(row["pending"] or "[]")
        except ValueError:
            pending = []
        return NativeSession(
            conversation_key=row["conversation_key"],
            conversation_id=row["conversation_id"],
            task_id=row["task_id"],
            agent_run_id=row["agent_run_id"],
            account_id=row["account_id"],
            request_seq=int(row["request_seq"] or 1),
            pending=pending if isinstance(pending, list) else [],
            updated_at=int(row["updated_at"] or 0),
        )

    def get(
        self, key: str, conversation_id: str = ""
    ) -> Optional[NativeSession]:
        if not key:
            return None
        with self.db.read() as conn:
            if conversation_id:
                row = conn.execute(
                    "SELECT * FROM native_sessions WHERE conversation_key = ? "
                    "AND conversation_id = ?",
                    (key, conversation_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM native_sessions WHERE conversation_key = ? "
                    "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
                    (key,),
                ).fetchone()
        return self._row(row) if row is not None else None

    def list(self, key: str) -> list[NativeSession]:
        if not key:
            return []
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM native_sessions WHERE conversation_key = ? "
                "ORDER BY updated_at DESC, rowid DESC",
                (key,),
            ).fetchall()
        return [self._row(row) for row in rows]

    def save(self, session: NativeSession) -> None:
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO native_sessions(conversation_key, conversation_id, "
                "task_id, agent_run_id, account_id, request_seq, pending, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(conversation_key, conversation_id) "
                "DO UPDATE SET task_id=excluded.task_id, "
                "agent_run_id=excluded.agent_run_id, account_id=excluded.account_id, "
                "request_seq=excluded.request_seq, pending=excluded.pending, "
                "updated_at=excluded.updated_at",
                (
                    session.conversation_key,
                    session.conversation_id,
                    session.task_id,
                    session.agent_run_id,
                    session.account_id,
                    int(session.request_seq),
                    json.dumps(session.pending, ensure_ascii=False),
                    int(time.time()),
                ),
            )
            # 分支数有上限：只留最近用过的几条，避免并发的短请求把表撑大
            conn.execute(
                "DELETE FROM native_sessions WHERE conversation_key = ? AND "
                "conversation_id NOT IN (SELECT conversation_id FROM native_sessions "
                "WHERE conversation_key = ? ORDER BY updated_at DESC, rowid DESC LIMIT ?)",
                (session.conversation_key, session.conversation_key, self.SLOT_LIMIT),
            )

    def clear(self, key: str, conversation_id: str = "") -> None:
        if not key:
            return
        with self.db.tx() as conn:
            if conversation_id:
                conn.execute(
                    "DELETE FROM native_sessions WHERE conversation_key = ? "
                    "AND conversation_id = ?",
                    (key, conversation_id),
                )
            else:
                conn.execute(
                    "DELETE FROM native_sessions WHERE conversation_key = ?", (key,)
                )

    def prune(self, ttl: int = 7 * 86400) -> None:
        with self.db.tx() as conn:
            conn.execute(
                "DELETE FROM native_sessions WHERE updated_at < ?",
                (int(time.time()) - max(3600, int(ttl)),),
            )


# ---------------------------------------------------------------------------
# 服务端历史续聊
#
# 官方客户端在已有会话里发新消息时，create_agent_task 的 user_input 只带
# 这一句新输入，历史靠 history_id_list 引用服务端存的历史条目；每轮 SSE
# 用 history 事件回传新增条目的 history_id。网关照此办理：会话 id 固定，
# 记下每轮收到的 ID，下一轮只发增量。下游每次都回传完整消息，所以要靠
# 指纹判断「这次的消息是在上次基础上顺延的」，否则整段重放。


def _digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()


def message_fingerprint(message: Mapping[str, Any]) -> dict[str, Any]:
    """下游消息的指纹：只记角色和内容哈希，不存正文。

    用户、系统消息比正文（图片比引用地址）；工具结果比 tool_call_id 和
    正文；assistant 只比工具调用的 id 与名字——回答正文是网关自己生成的，
    客户端回传时可能被裁掉思考段或改了空白，不作为不一致的依据。
    """

    role = str(message.get("role") or "user").lower()
    item: dict[str, Any] = {"role": role}
    if role == "assistant":
        calls: list[list[str]] = []
        for call in message.get("tool_calls") or []:
            if not isinstance(call, Mapping):
                continue
            function = call.get("function")
            if not isinstance(function, Mapping):
                function = call
            calls.append(
                [str(call.get("id") or ""), str(function.get("name") or "")]
            )
        item["calls"] = calls
        return item
    if role == "tool":
        item["tool_call_id"] = str(message.get("tool_call_id") or "")
    content = message.get("content")
    item["text"] = _digest(_text_of(content))
    images: list[str] = []
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, Mapping):
                continue
            if str(part.get("type") or "").lower() in {
                "image_url",
                "image",
                "input_image",
            }:
                images.append(
                    json.dumps(part.get("image_url"), sort_keys=True, ensure_ascii=False)
                )
    item["images"] = images
    return item


def incremental_tail(
    covered: Iterable[Mapping[str, Any]],
    messages: Iterable[Mapping[str, Any]],
) -> Optional[list[Mapping[str, Any]]]:
    """已知历史覆盖 ``covered`` 时，``messages`` 里哪些是新一轮的用户输入。

    返回 None 表示不是顺延（历史被改写或压缩、末尾不是新的用户消息），
    调用方必须整段重放。中间允许夹着不带工具调用的 assistant 回答：那是
    上一轮服务端生成、已经进了历史的最终回答，不必再发。
    """

    known = list(covered)
    items = [message for message in messages if isinstance(message, Mapping)]
    if not known or len(items) <= len(known):
        return None
    marks = [message_fingerprint(message) for message in items]
    if marks[: len(known)] != known:
        return None
    tail = items[len(known) :]
    for message in tail[:-1]:
        if (
            str(message.get("role") or "").lower() == "assistant"
            and not message.get("tool_calls")
        ):
            continue
        return None
    if str(tail[-1].get("role") or "").lower() != "user":
        return None
    return [
        message
        for message in tail
        if str(message.get("role") or "").lower() == "user"
    ]


@dataclass
class HistoryPlan:
    # replay：整段重放、换新会话；incremental：历史原样顺延，只发增量；
    # anchor：客户端把历史压缩或改写过了，改用服务端历史 + 最后一条新提问续接；
    # bridge：客户端只发来一小段视图（问答复述、压缩摘要），把这段当尾巴挂到
    #         服务端历史后面续接；
    # followup：工具结果之后夹带了用户输入，用服务端历史 + 工具结果和追加输入续接
    mode: str = "replay"
    conversation_id: str = ""
    history_ids: list[str] = field(default_factory=list)
    tail: list[Mapping[str, Any]] = field(default_factory=list)


# 实测历史 ID 超过 990 个（上游 history_message_limit=1000）时上游直接返回空
# 响应；而只带最近一部分 ID 虽然能用，模型却完全记不得被丢掉的早期内容。
# 所以接近上限时不续接，换新会话整段重放，让 ID 重新起算。
HISTORY_ID_LIMIT = 950


# 服务端会话闲置超过这么久就不再续接。客户端换新任务时常用同一句开场
# （比如同一个说明文件路径），只靠内容判断会把旧任务认成同一条会话
# （实测闲置 8 小时后串到上一个任务的上下文）；24 小时内仍支持隔夜续聊，
# 更久就整段重放、重新起算。0 表示不做时间限制。
HISTORY_IDLE_TTL = 24 * 3600


def state_is_fresh(state: Any, ttl: int, now: Optional[int] = None) -> bool:
    """会话状态是否还值得续接；ttl <= 0 表示不限制。"""

    if ttl <= 0:
        return True
    updated = int(getattr(state, "updated_at", 0) or 0)
    if updated <= 0:
        # 老记录没有时间戳：按可用处理，避免升级后集体断掉续接
        return True
    return (now or int(time.time())) - updated <= ttl


def _mark_of(value: Mapping[str, Any]) -> str:
    return json.dumps(dict(value), sort_keys=True, ensure_ascii=False)


def same_conversation_root(
    covered: Iterable[Mapping[str, Any]],
    items: Iterable[Mapping[str, Any]],
) -> bool:
    """这次请求是不是同一条对话的延续。

    客户端跨任务复用同一个会话 id 时，新开一句「你好」也会落进老会话的
    状态里；续接前必须确认根对得上。助手回复的指纹只记调用 id、不记正文
    （客户端回传时可能裁掉思考段），不能当证据。

    带新用户输入的请求要求至少两条用户消息/工具结果能对上：新任务常用
    同一句开场（比如同一个说明文件路径），只对上这一句不足以证明是同
    一条会话。只跟新工具结果的续轮放宽到一条：工具结果不会凭空出现在
    别的会话里。
    """

    known = {_mark_of(item) for item in covered if isinstance(item, Mapping)}
    rows = [item for item in items if isinstance(item, Mapping)]
    if not known or not rows:
        return False
    matched = 0
    has_new_user = False
    for item in rows:
        role = str(item.get("role") or "").lower()
        if role in {"system", "developer", "assistant"}:
            continue
        if _mark_of(message_fingerprint(item)) in known:
            matched += 1
        elif role == "user":
            has_new_user = True
    return matched >= (2 if has_new_user else 1)


def anchor_tail(
    covered: Iterable[Mapping[str, Any]],
    messages: Iterable[Mapping[str, Any]],
) -> Optional[list[Mapping[str, Any]]]:
    """历史被客户端压缩后，还能安全续接的部分。

    客户端接近上下文上限时会压缩自己的历史（丢中间、留头尾），前缀于是对
    不上，按原逻辑只能整段重放。实测上游缓存只认严格前缀，重放等于把全部
    输入重新计费，单价是续接的五倍以上。

    只接受「压缩」不接受「改写」：客户端现有的每条消息都必须能在服务端历
    史里按顺序找到（子序列）。客户端改掉某条工具结果或用户输入时，服务端
    历史里是旧内容，续接会让模型看不到修改，必须继续整段重放。
    最后一条必须是新的用户提问；工具结果与助手回答都由服务端历史承载。
    """

    items = [message for message in messages if isinstance(message, Mapping)]
    known = [message for message in covered if isinstance(message, Mapping)]
    if not items or not known:
        return None
    # 新任务也可能复用同一个会话 id：根对不上就不要接老历史
    if not same_conversation_root(known, items):
        return None
    last = items[-1]
    if str(last.get("role") or "").lower() != "user":
        return None

    def mark(value: Mapping[str, Any]) -> str:
        # covered 里存的已经是指纹，不能再算一次；只有下游消息才需要指纹
        return json.dumps(dict(value), sort_keys=True, ensure_ascii=False)

    known_marks = [mark(item) for item in known]
    # 客户端当前的已发生消息必须是服务端历史的有序子序列（压缩只丢、不改）
    cursor = 0
    for item in items[:-1]:
        target = mark(message_fingerprint(item))
        while cursor < len(known_marks) and known_marks[cursor] != target:
            cursor += 1
        if cursor >= len(known_marks):
            return None
        cursor += 1
    # 重试同一条提问时不要再发一次：它已经在服务端历史里了
    if mark(message_fingerprint(last)) in known_marks:
        return None
    return [last]


# 客户端整段回传历史、末尾是新工具结果时，能当文本重发的最大条数。正常
# 工具轮只有 1–3 条；超过这个数说明历史被改写或整体换了，必须整段重放。
CONTINUATION_TAIL_LIMIT = 8


def continuation_tail(
    covered: Iterable[Mapping[str, Any]],
    messages: Iterable[Mapping[str, Any]],
) -> Optional[list[Mapping[str, Any]]]:
    """历史对得上、但末尾多了新内容时，可以只发的新增部分。

    agent 客户端常见的形态是整段回传历史、最后跟一条工具结果。以前只有
    「末尾是新用户提问」才算续接，其余一律整段重放——会话长到几十万字符
    时，每个工具轮都要重放一遍，单价是续接的五倍以上。

    这里把规则放宽到工具轮：前面已发生的消息必须能在服务端历史里按顺序
    找到（压缩只丢、不改），新增的尾巴只允许工具结果、用户消息和带工具
    调用的助手消息，且不超过 ``CONTINUATION_TAIL_LIMIT`` 条。
    """

    items = [message for message in messages if isinstance(message, Mapping)]
    known = [message for message in covered if isinstance(message, Mapping)]
    if not items or not known:
        return None
    if not same_conversation_root(known, items):
        return None

    def mark(value: Mapping[str, Any]) -> str:
        return json.dumps(dict(value), sort_keys=True, ensure_ascii=False)

    known_marks = [mark(item) for item in known]
    known_set = set(known_marks)
    cursor = 0
    split = -1
    for index, item in enumerate(items):
        target = mark(message_fingerprint(item))
        scan = cursor
        while scan < len(known_marks) and known_marks[scan] != target:
            scan += 1
        if scan >= len(known_marks):
            split = index
            break
        cursor = scan + 1
    # 首条就是新的（不是同一段历史）或全部都在历史里（重试/纯压缩）
    if split <= 0:
        return None
    tail = items[split:]
    if len(tail) > CONTINUATION_TAIL_LIMIT:
        return None
    # 最近一轮助手调用必须收齐结果：只回灌一部分就追加用户输入时，续接会让
    # 模型看到一个永远没有结果的服务端调用，交回整段重放。客户端没有回传
    # 发起调用的那条 assistant 消息时（调用本身在服务端历史里）不做此判断。
    call_ids: set[str] = set()
    for message in items:
        if str(message.get("role") or "").lower() != "assistant":
            continue
        calls = message.get("tool_calls")
        if isinstance(calls, list) and calls:
            call_ids = {
                str(call.get("id") or "")
                for call in calls
                if isinstance(call, Mapping)
            }
    tail_results = {
        str(message.get("tool_call_id") or "")
        for message in tail
        if str(message.get("role") or "").lower() == "tool"
    }
    if tail_results and call_ids and tail_results != call_ids:
        return None
    for message in tail:
        target = mark(message_fingerprint(message))
        # 尾巴里混进了历史已有的内容：是压缩视图或改写过的历史，不续接
        if target in known_set:
            return None
        role = str(message.get("role") or "").lower()
        if role in {"tool", "user"}:
            continue
        if role == "assistant" and message.get("tool_calls"):
            continue
        return None
    return tail


def plan_history_turn(
    state: Optional[NativeHistory],
    messages: Iterable[Mapping[str, Any]],
    account_id: str,
) -> HistoryPlan:
    """决定这一轮怎么发；先于「服务端缺不缺历史」的查询，后者由调用方做。"""

    if (
        state is None
        or not state.history_ids
        or state.account_id != account_id
        or len(state.history_ids) > HISTORY_ID_LIMIT
    ):
        return HistoryPlan()
    tail = incremental_tail(state.covered, messages)
    if tail is not None:
        return HistoryPlan(
            "incremental", state.conversation_id, list(state.history_ids), tail
        )
    anchored = anchor_tail(state.covered, messages)
    if anchored is not None:
        return HistoryPlan(
            "anchor", state.conversation_id, list(state.history_ids), anchored
        )
    return HistoryPlan()


# 客户端只回传一小段视图时（问答复述、客户端压缩后的摘要），续接规则通常
# 对不上；这一段直接当尾巴挂到服务端历史后面，比整段重放便宜两个数量级。
BRIDGE_MAX_CHARS = 32000
# 服务端会话至少要比这段视图大这么多倍，才值得桥接过去
BRIDGE_MIN_SLOT_RATIO = 4


def bridge_tail(
    state: NativeHistory,
    messages: Iterable[Mapping[str, Any]],
    payload_chars: int,
) -> Optional[list[Mapping[str, Any]]]:
    """把一小段客户端视图接到已有的服务端历史上。

    只用于「同一条会话、客户端这次只发了很短的一截」：整段重放会丢掉前面
    的任务（实测出现模型只看见最后一段代码），而这条会话的历史其实还在。
    历史重放过、或这段视图本身很长时都不桥接，交给原逻辑。
    """

    items = [message for message in messages if isinstance(message, Mapping)]
    covered = [item for item in state.covered if isinstance(item, Mapping)]
    if not items or payload_chars <= 0 or payload_chars > BRIDGE_MAX_CHARS:
        return None
    if not covered or len(covered) < max(2, len(items) * BRIDGE_MIN_SLOT_RATIO):
        return None
    marks = [message_fingerprint(message) for message in items]
    # 最后一条已经进过历史：客户端在重试同一问，交给增量/anchor 判定
    if marks[-1] in covered:
        return None
    # 必须确认是同一条对话：新任务复用同一个会话 id 时，一句「你好」不能
    # 挂到老会话上，否则模型会带着上一个任务的上下文回答。根判定已经要求
    # 至少两条用户/工具消息对得上，这里不再重复统计。
    if not same_conversation_root(covered, items):
        return None
    return items


def plan_history_turn_multi(
    states: Iterable[Optional[NativeHistory]],
    messages: Iterable[Mapping[str, Any]],
    account_id: str,
    payload_chars: int = 0,
    allow_tool_tail: bool = True,
    ttl: int = 0,
    allow_bridge: bool = True,
) -> tuple[HistoryPlan, Optional[NativeHistory]]:
    """在同一个 key 的多个上游会话里挑一条能续接的。

    优先级：前缀顺延（增量）> 压缩后锚定 > 短片桥接。同一档里优先最近活跃
    的会话，其次才比历史覆盖长度。闲置超过 ``ttl`` 秒的会话不参与续接：
    客户端换新任务时可能撞上同一个会话键，接上去会带着旧任务的上下文回答。
    history_id 超过上限的会话不再续接（上游会裁掉早期内容），让调用方新建
    一条重新起算。
    ``allow_bridge`` 关掉时不做短片桥接：桥接只数命中条数、不校验内容，
    同一个键下挤着好几条会话时会把新会话的短视图挂到旧历史上，由调用方
    决定敢不敢桥接。
    """

    items = [message for message in messages if isinstance(message, Mapping)]
    usable = [
        state
        for state in states
        if state is not None
        and state.history_ids
        and state.account_id == account_id
        and len(state.history_ids) <= HISTORY_ID_LIMIT
        and state_is_fresh(state, ttl)
    ]
    if not items or not usable:
        return HistoryPlan(), None
    best: Optional[NativeHistory] = None
    best_tail: Optional[list[Mapping[str, Any]]] = None
    for state in usable:
        tail = incremental_tail(state.covered, items)
        if tail is None:
            continue
        if best is None or len(state.covered) > len(best.covered):
            best, best_tail = state, tail
    if best is not None and best_tail is not None:
        return (
            HistoryPlan(
                "incremental", best.conversation_id, list(best.history_ids), best_tail
            ),
            best,
        )
    # 多条会话都能接时优先最近活跃的那条：新任务常与旧任务共用第一句，
    # 按历史长度排会让闲置很久的大会话抢走本轮。
    ordered = sorted(
        usable,
        key=lambda state: (
            int(getattr(state, "updated_at", 0) or 0),
            len(state.covered),
        ),
        reverse=True,
    )
    # 历史对得上、末尾是新工具结果：只发新增的尾巴（正常工具轮）。
    # 关掉「工具结果续聊」时退回整段重放，保持开关语义。
    if allow_tool_tail:
        for state in ordered:
            led = continuation_tail(state.covered, items)
            if led is not None:
                return (
                    HistoryPlan(
                        "anchor", state.conversation_id, list(state.history_ids), led
                    ),
                    state,
                )
    for state in ordered:
        anchored = anchor_tail(state.covered, items)
        if anchored is not None:
            return (
                HistoryPlan(
                    "anchor", state.conversation_id, list(state.history_ids), anchored
                ),
                state,
            )
    chars = int(payload_chars or 0)
    if chars <= 0 and len(items) <= 64:
        chars = sum(len(_text_of(message.get("content"))) + 24 for message in items)
    if allow_bridge and 0 < chars <= BRIDGE_MAX_CHARS:
        for state in ordered:
            bridged = bridge_tail(state, items, chars)
            if bridged is not None:
                return (
                    HistoryPlan(
                        "bridge",
                        state.conversation_id,
                        list(state.history_ids),
                        bridged,
                    ),
                    state,
                )
    return HistoryPlan(), None


def history_plan_reason_multi(
    states: Iterable[Optional[NativeHistory]],
    messages: Iterable[Mapping[str, Any]],
    account_id: str,
) -> str:
    """诊断用：多槽位都续不上时，说明最接近的那条为什么不行。"""

    rows = [state for state in states if state is not None]
    if not rows:
        return "no_history_state"
    best = max(rows, key=lambda state: len(state.covered))
    return history_plan_reason(best, messages, account_id)


def followup_tail(
    session: NativeSession, messages: Iterable[Mapping[str, Any]]
) -> Optional[list[Mapping[str, Any]]]:
    """工具结果之后夹带用户输入时，用服务端历史续接要发的消息。

    ``commit_toolcall_result`` 接不住追加的用户输入，以前只能整段重放；而
    工具轮的调用和结果由服务端保存、从没当文本发过，重放等于把整段上下文
    按冷价重新计费。同一个会话用 ``history_id_list`` 引用服务端历史，只把
    「工具结果 + 追加输入」当文本发，实测 39 万 token 的上下文命中 99.95%。

    发起调用的 assistant 消息留在服务端历史里，这里从它之后第一条起取。只
    接受最规整的形态：这些调用的结果齐全，之后只有用户消息。夹了别的（结果
    缺失、重复、别的工具、助手消息）就不续，交给调用方整段重放，免得静默
    丢内容。
    """

    items = [message for message in messages if isinstance(message, Mapping)]
    pending_ids = {str(item.get("id") or "") for item in session.pending or []}
    if not pending_ids:
        return None
    call_index = -1
    for index, message in enumerate(items):
        if str(message.get("role") or "").lower() != "assistant":
            continue
        calls = message.get("tool_calls")
        if isinstance(calls, list) and any(
            isinstance(call, Mapping)
            and str(call.get("id") or "") in pending_ids
            for call in calls
        ):
            call_index = index
    if call_index < 0 or call_index + 1 >= len(items):
        return None
    first = call_index + 1
    seen: set[str] = set()
    for message in items[first:]:
        role = str(message.get("role") or "").lower()
        if role == "user":
            continue
        call_id = str(message.get("tool_call_id") or "")
        if role != "tool" or call_id not in pending_ids or call_id in seen:
            return None
        seen.add(call_id)
    if seen != pending_ids:
        return None
    return items[first:]


# 客户端压缩历史后，待回灌的工具结果可能整条被裁掉。commit 无从下手，整段
# 重放又会丢掉任务状态（实测表现为模型写一段总结就收尾）。补一条结果说明再
# 用服务端历史继续，比换一条新会话便宜，也不会让模型误以为任务已经结束。
DROPPED_RESULT_NOTE = "（工具结果未回传：客户端压缩了历史，请基于已知信息继续。）"


def dropped_pending_tail(
    state: Optional[NativeHistory],
    session: Optional[NativeSession],
    messages: Iterable[Mapping[str, Any]],
) -> Optional[list[Mapping[str, Any]]]:
    """压缩视图把待回灌结果裁掉时，用来续接服务端历史的尾巴。

    只在能确认是同一条对话时返回：根指纹对得上，且客户端视图不比服务端
    历史长。补出来的结果按 pending 顺序排在前面，新增的用户输入接在最后。
    """

    if state is None or session is None or not session.pending:
        return None
    items = [message for message in messages if isinstance(message, Mapping)]
    # 只有「客户端视图比服务端历史短」才是压缩；变长说明是正常追加，
    # 待回灌结果缺失另有原因，交给原逻辑处理。
    if not items or len(items) > len(state.covered):
        return None
    if not same_conversation_root(state.covered, items):
        return None
    pending_ids = [
        str(item.get("id") or "")
        for item in session.pending
        if isinstance(item, Mapping) and str(item.get("id") or "")
    ]
    if not pending_ids:
        return None
    provided: dict[str, Any] = {}
    for message in items:
        if str(message.get("role") or "").lower() != "tool":
            continue
        call_id = str(message.get("tool_call_id") or "")
        if call_id in pending_ids:
            provided[call_id] = message.get("content")
    tail: list[Mapping[str, Any]] = [
        {
            "role": "tool",
            "tool_call_id": call_id,
            "content": provided.get(call_id) or DROPPED_RESULT_NOTE,
        }
        for call_id in pending_ids
    ]
    known = {_mark_of(item) for item in state.covered if isinstance(item, Mapping)}
    fresh_user: Optional[Mapping[str, Any]] = None
    for message in items:
        if str(message.get("role") or "").lower() != "user":
            continue
        if _mark_of(message_fingerprint(message)) not in known:
            fresh_user = message
    if fresh_user is not None:
        tail.append(fresh_user)
    return tail


def plan_dropped_pending_turn(
    state: Optional[NativeHistory],
    session: Optional[NativeSession],
    tail: Optional[list[Mapping[str, Any]]],
    account_id: str,
    ttl: int = 0,
) -> HistoryPlan:
    """把补出来的工具结果接回同一条服务端历史；条件不够就返回重放。"""

    if (
        state is None
        or session is None
        or not state.history_ids
        or not tail
        or state.account_id != account_id
        or session.account_id != account_id
        or state.conversation_id != session.conversation_id
        or len(state.history_ids) > HISTORY_ID_LIMIT
        or not state_is_fresh(state, ttl)
    ):
        return HistoryPlan()
    return HistoryPlan(
        "followup", state.conversation_id, list(state.history_ids), tail
    )


def plan_followup_turn(
    state: Optional[NativeHistory],
    session: Optional[NativeSession],
    messages: Iterable[Mapping[str, Any]],
    account_id: str,
    ttl: int = 0,
) -> HistoryPlan:
    """工具结果后夹带用户输入时的续接方案；接不了就返回重放。"""

    if (
        state is None
        or not state.history_ids
        or state.account_id != account_id
        or session is None
        or session.account_id != account_id
        or state.conversation_id != session.conversation_id
        or len(state.history_ids) > HISTORY_ID_LIMIT
        or not state_is_fresh(state, ttl)
        or not state_is_fresh(session, ttl)
    ):
        return HistoryPlan()
    tail = followup_tail(session, messages)
    if tail is None:
        return HistoryPlan()
    return HistoryPlan("followup", state.conversation_id, list(state.history_ids), tail)


# --- 会话重建（rebase） -----------------------------------------------------
#
# 服务端历史只增不减；增量续聊又不经过裁剪，会话一路涨到上游的压缩线后，
# 上游会直接结束本轮、不给正文也不给工具调用（实测 83 万 token 时开始返空）。
# 这里复用「原生通道历史占比」这个设置：涨到占比线就整段重放一次，重放时
# 裁到占比的 75%，留出足够余量——按字符估算 token 会有误差，余量太小会
# 每轮都触发重建、相当于每轮整段重放。
REBASE_HEADROOM = 0.75


def rebase_threshold(input_limit: int, ratio: float) -> int:
    """超过这个 token 数就重建会话；比例为 0 表示用户关掉了裁剪。"""

    if ratio <= 0 or input_limit <= 0:
        return 0
    return int(input_limit * ratio)


# 错误触发（空轮、只出思考没调用）并不等于上下文已满：实测 53.7 万 / 79.5 万
# 也会命中，重建等于白花一次整段重放和 AI 总结。只有会话已经接近触发线时
# 才按错误重建；离得远时继续用原会话续接，让模型在同一上下文里重试一轮。
REBASE_ERROR_MIN_RATIO = 0.8


def rebase_candidates(
    states: Iterable[Optional[NativeHistory]],
    input_limit: int,
    ratio: float,
    account_id: str,
) -> list[str]:
    """需要重建的上游会话（达到占比线，或接近占比线时上一轮出错）。"""

    limit = rebase_threshold(input_limit, ratio)
    if limit <= 0:
        return []
    near = int(limit * REBASE_ERROR_MIN_RATIO)
    stale: list[str] = []
    for state in states:
        if state is None or state.account_id != account_id:
            continue
        if state.prompt_tokens >= limit:
            stale.append(state.conversation_id)
        elif state.needs_rebase and (
            state.prompt_tokens <= 0 or state.prompt_tokens >= near
        ):
            # 从没实测过 token（新建会话就返空）时保持旧行为，避免反复撞空轮
            stale.append(state.conversation_id)
    return stale


# 上游 error 事件里与账号无关的码。算成账号故障会把健康账号打进冷却，
# 并触发换号整段重放（实测 4031 一天冷却三个账号、5 秒内重放三次 50 万
# 字符）。4031 不带 message，只能按码归类。
NON_ACCOUNT_ERROR_CODES = frozenset(
    {
        "1005",
        "3003",
        "9102",
        "400006",
        "400007",
        "400008",
        "995000",
        "4031",
        "9090",
        "991210",
    }
)
# 上游把「工具调用写坏」也当错误返回：这是请求/模型侧问题，换号重放没用。
NON_ACCOUNT_ERROR_MARKERS = (
    "invalid tool call",
    "param is invalid",
    "invalid parameter",
    "invalidparameter",
    "model is unknown",
    "config item is empty",
    "failed to select model",
    "model service is unavailable",
)


def error_is_account_fault(code: Any, message: Any) -> bool:
    """上游 error 事件该不该算到账号头上；算才冷却、才换号重放。"""

    if str(code or "") in NON_ACCOUNT_ERROR_CODES:
        return False
    lowered = str(message or "").lower()
    return not any(marker in lowered for marker in NON_ACCOUNT_ERROR_MARKERS)


# 带工具却只出思考（或干脆什么都没出）时，长上下文往往已经贴着上游压缩线；
# 这一轮报错，下一轮直接重建，避免连续撞同一条会话。
REBASE_ERRORS = (
    "model returned reasoning but no tool call",
    "model returned neither text nor a tool call",
)


def should_rebase_on_error(error: str) -> bool:
    text = str(error or "")
    return any(item in text for item in REBASE_ERRORS)


def history_plan_reason(
    state: Optional[NativeHistory],
    messages: Iterable[Mapping[str, Any]],
    account_id: str,
) -> str:
    """诊断用：解释 ``plan_history_turn`` 为什么给不出续接方案。只供日志。"""

    if state is None:
        return "no_history_state"
    if not state.history_ids:
        return "no_history_ids"
    if state.account_id != account_id:
        return "account_changed"
    if len(state.history_ids) > HISTORY_ID_LIMIT:
        return "too_many_history_ids"
    known = list(state.covered)
    items = [message for message in messages if isinstance(message, Mapping)]
    if len(items) <= len(known):
        return f"not_extended({len(items)}<={len(known)})"
    marks = [message_fingerprint(message) for message in items]
    for index, (mark, old) in enumerate(zip(marks, known)):
        if mark != old:
            return f"prefix_mismatch@{index}/{len(known)}:{old.get('role')}"
    return "tail_shape"


@dataclass
class NativeHistory:
    conversation_key: str = ""
    conversation_id: str = ""
    account_id: str = ""
    history_ids: list[str] = field(default_factory=list)
    covered: list[dict[str, Any]] = field(default_factory=list)
    # 上一轮上游实测的输入 token；接近预算时触发重建，避免撞上游压缩线
    prompt_tokens: int = 0
    # 上一轮原生返空轮，下一轮强制整段重放
    needs_rebase: bool = False
    updated_at: int = 0


class NativeHistoryStore:
    """每个会话的服务端历史：固定的 conversation_id、已收到的 history_id、
    这些历史覆盖到下游消息的哪一条。同一 key 允许多行（并行分支）。"""

    SLOT_LIMIT = 6

    def __init__(self, db: Any) -> None:
        self.db = db

    @staticmethod
    def _loads(text: Any, default: Any) -> Any:
        try:
            value = json.loads(text or "[]")
        except (TypeError, ValueError):
            return default
        return value if isinstance(value, type(default)) else default

    def _row(self, row: Any) -> NativeHistory:
        return NativeHistory(
            conversation_key=row["conversation_key"],
            conversation_id=row["conversation_id"],
            account_id=row["account_id"] or "",
            history_ids=self._loads(row["history_ids"], []),
            covered=self._loads(row["covered"], []),
            prompt_tokens=int(row["prompt_tokens"] or 0),
            needs_rebase=bool(row["needs_rebase"]),
            updated_at=int(row["updated_at"] or 0),
        )

    def get(
        self, key: str, conversation_id: str = ""
    ) -> Optional[NativeHistory]:
        if not key:
            return None
        with self.db.read() as conn:
            if conversation_id:
                row = conn.execute(
                    "SELECT * FROM native_history WHERE conversation_key = ? "
                    "AND conversation_id = ?",
                    (key, conversation_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM native_history WHERE conversation_key = ? "
                    "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
                    (key,),
                ).fetchone()
        return self._row(row) if row is not None else None

    def list(self, key: str) -> list[NativeHistory]:
        """同一 key 下的所有上游会话，最近更新的在前。"""

        if not key:
            return []
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM native_history WHERE conversation_key = ? "
                "ORDER BY updated_at DESC, rowid DESC",
                (key,),
            ).fetchall()
        return [self._row(row) for row in rows]

    def record(
        self,
        key: str,
        conversation_id: str,
        account_id: str,
        history_ids: Iterable[str],
        messages: Iterable[Mapping[str, Any]],
    ) -> None:
        """轮次成功后更新这一条上游会话；其它分支的行原样保留。"""

        if not key or not conversation_id:
            return
        added = [str(item) for item in history_ids if item]
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT history_ids FROM native_history WHERE conversation_key = ? "
                "AND conversation_id = ?",
                (key, conversation_id),
            ).fetchone()
            ids = self._loads(row["history_ids"], []) if row is not None else []
            for item in added:
                if item not in ids:
                    ids.append(item)
            covered = [
                message_fingerprint(message)
                for message in messages
                if isinstance(message, Mapping)
            ]
            conn.execute(
                "INSERT INTO native_history(conversation_key, conversation_id, "
                "account_id, history_ids, covered, updated_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(conversation_key, conversation_id) "
                "DO UPDATE SET account_id=excluded.account_id, "
                "history_ids=excluded.history_ids, covered=excluded.covered, "
                "needs_rebase=0, updated_at=excluded.updated_at",
                (
                    key,
                    conversation_id,
                    account_id,
                    json.dumps(ids, ensure_ascii=False),
                    json.dumps(covered, ensure_ascii=False),
                    int(time.time()),
                ),
            )
            conn.execute(
                "DELETE FROM native_history WHERE conversation_key = ? AND "
                "conversation_id NOT IN (SELECT conversation_id FROM native_history "
                "WHERE conversation_key = ? ORDER BY updated_at DESC, rowid DESC LIMIT ?)",
                (key, key, self.SLOT_LIMIT),
            )

    def set_prompt_tokens(
        self, key: str, conversation_id: str, prompt_tokens: int
    ) -> None:
        """记下这一轮上游实测的输入 token，下一轮据此判断要不要重建会话。"""

        if not key or not conversation_id or prompt_tokens <= 0:
            return
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE native_history SET prompt_tokens = ?, updated_at = ? "
                "WHERE conversation_key = ? AND conversation_id = ?",
                (int(prompt_tokens), int(time.time()), key, conversation_id),
            )

    def mark_rebase(self, key: str, conversation_id: str) -> None:
        """上一轮原生返空轮：下一轮不要再续接，直接整段重放。"""

        if not key or not conversation_id:
            return
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE native_history SET needs_rebase = 1, updated_at = ? "
                "WHERE conversation_key = ? AND conversation_id = ?",
                (int(time.time()), key, conversation_id),
            )

    def clear(self, key: str, conversation_id: str = "") -> None:
        if not key:
            return
        with self.db.tx() as conn:
            if conversation_id:
                conn.execute(
                    "DELETE FROM native_history WHERE conversation_key = ? "
                    "AND conversation_id = ?",
                    (key, conversation_id),
                )
            else:
                conn.execute(
                    "DELETE FROM native_history WHERE conversation_key = ?", (key,)
                )

    def prune(self, ttl: int = 7 * 86400) -> None:
        with self.db.tx() as conn:
            conn.execute(
                "DELETE FROM native_history WHERE updated_at < ?",
                (int(time.time()) - max(3600, int(ttl)),),
            )


def builtin_subagent_pending(pending: Iterable[Mapping[str, Any]]) -> bool:
    """待回灌的调用里是否有映射过的内置 Task。

    上游把内置 Task 当服务端子代理：commit 它的结果会触发 ``subagent_create``
    （description 为空、拿不到任务），父任务收不到工具结果。这类轮次不能
    commit，只能用整段历史重建。
    """

    for item in pending or []:
        if isinstance(item, Mapping) and item.get("patch") is not None:
            return True
    return False


def pending_for_messages(
    session: Optional[NativeSession], messages: Iterable[Mapping[str, Any]]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """找出本轮要回灌的工具调用，以及它们的返回值。"""

    if session is None or not session.pending:
        return [], {}
    contents: dict[str, Any] = {}
    matched: list[dict[str, Any]] = []
    pending_ids = {str(item.get("id") or "") for item in session.pending}
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        if str(message.get("role") or "").lower() != "tool":
            continue
        call_id = str(message.get("tool_call_id") or "")
        if call_id in pending_ids:
            contents[call_id] = message.get("content")
    for item in session.pending:
        call_id = str(item.get("id") or "")
        if call_id in contents:
            matched.append(dict(item, agent_run_id=session.agent_run_id))
    return matched, contents


def _has_payload(content: Any) -> bool:
    """用户消息是否带了实际内容（文字或图片、附件）。"""

    if content is None:
        return False
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, (list, tuple)):
        for part in content:
            if isinstance(part, str):
                if part.strip():
                    return True
            elif part is not None:
                return True
        return False
    return True


def has_followup_instruction(
    session: Optional[NativeSession], messages: Iterable[Mapping[str, Any]]
) -> bool:
    """工具结果之后是否还带着新的用户输入。

    ``commit_toolcall_result`` 只能回灌工具结果，接不住同一请求里追加的
    用户指令（以及图片）；检测到这种请求时调用方必须放弃续接，改走整段
    历史重放，否则新内容会被静默丢弃。
    """

    if session is None or not session.pending:
        return False
    pending_ids = {str(item.get("id") or "") for item in session.pending}
    first_tool = -1
    last_user = -1
    for index, message in enumerate(messages):
        if not isinstance(message, Mapping):
            continue
        role = str(message.get("role") or "user").lower()
        if role == "tool":
            if first_tool < 0 and str(message.get("tool_call_id") or "") in pending_ids:
                first_tool = index
        elif role == "user" and _has_payload(message.get("content")):
            last_user = index
    return first_tool >= 0 and last_user > first_tool


# ---------------------------------------------------------------------------
# 发起频率

_gate_locks: dict[str, asyncio.Lock] = {}
_gate_last: dict[str, float] = {}
# 每个账号正在进行的原生请求数：只有已有请求在途时才需要错开起跑，
# 账号空闲时直接放行，单请求不必为空转的保护间隔买单。
_gate_inflight: dict[str, int] = {}


async def gate(account_id: str, interval: float) -> bool:
    """同一账号有原生请求在途时，新请求的起点至少间隔 interval 秒。

    返回是否登记了在途计数；调用方在流结束后用 gate_release 还回去。
    只有并发堆在一起时才排队：串行请求之间无论隔多久都不会被这道闸拖住。
    """

    if interval <= 0 or not account_id:
        return False
    lock = _gate_locks.setdefault(account_id, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        last = _gate_last.get(account_id, 0.0)
        if _gate_inflight.get(account_id, 0) > 0:
            wait = interval - (now - last)
            if wait > 0:
                await asyncio.sleep(wait)
        _gate_last[account_id] = time.monotonic()
        _gate_inflight[account_id] = _gate_inflight.get(account_id, 0) + 1
        return True


def gate_release(account_id: str) -> None:
    """一次原生请求结束，把 gate 的在途计数还回去。"""

    if not account_id:
        return
    count = _gate_inflight.get(account_id, 0) - 1
    if count > 0:
        _gate_inflight[account_id] = count
    else:
        _gate_inflight.pop(account_id, None)
