"""Trae 原生 agent 通道（/api/agent/v3）。

网关用它把下游 OpenAI ``tools`` 注入成 MCP 工具，直接拿上游原生
``tool_call``；比在提示词里塞工具定义可靠。请求体用 masticate
（AES-256-GCM）加密，无需 X-Helios/X-Medusa。上游限制同一账号的
发起频率，所以每个账号的请求起点在 :func:`gate` 里串行限速。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Iterable, Mapping, Optional

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..runtime import release_free_heap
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
READ_TOOL_RESULT_NAME = "read_tool_result"
MCP_TOOL_PREFIX = "mcp_local_"

# V5 输出超限续写时，上游要求 source_request_id 等于原请求的
# x-trae-request-id；stream_native 每次发请求时写入，adapt_v5 在 987 错误里取用。
CURRENT_TRAE_REQUEST_ID: ContextVar[str] = ContextVar(
    "trae_request_id", default=""
)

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
    # chat_memory 配置在上下文超过约 50 万 token 时会让上游先下发
    # obtain_context {"contexts":["chat_memory"]} 然后空轮收尾；关掉后
    # 900k token 的原生请求可正常返回工具调用（实测 prompt_tokens ~898k）。
    "enable_chat_memory_user_config": False,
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
    completed: bool = False
    # V5 原生协议状态；V3 会话保持空值即可。
    protocol: str = "v3"
    context_id: str = ""
    user_message_id: str = ""
    history_ids: list[str] = field(default_factory=list)
    histories: list[dict[str, Any]] = field(default_factory=list)
    # V5 同一轮里网关已代答/执行的工具结果，需和客户端结果一起回灌。
    auto_results: list[dict[str, Any]] = field(default_factory=list)
    # V5 高上下文/已压缩后的请求需要持续带 after_compaction=true，
    # 否则工具续接时服务端会再次要求压缩并报 5100012。
    after_compaction: bool = False
    # V5 同一请求里各轮 generate 的输入 token 之和。上游按轮计费，账单分摊
    # 拿它当权重；给客户端的 prompt_tokens 是单轮的上下文大小。
    billed_prompt_tokens: int = 0
    # 给客户端和用量记录的单轮输入 token 最大值。账单结算算缓存命中时
    # 要拿它当基数，否则累计值算出的缓存会超过这条记录的单轮 prompt。
    reported_prompt_tokens: int = 0
    # 各轮累计的缓存输入与输出 token，与 billed_prompt_tokens 同口径，
    # 只用作积分分摊的权重。
    billed_cached_tokens: int = 0
    billed_completion_tokens: int = 0
    # V5 这一轮模型直接按工具名发出的调用被服务端拒绝时，记下这些名字；
    # 同一请求内重建时据此追加提醒。
    rejected_tool_names: list[str] = field(default_factory=list)

    @property
    def usage_id(self) -> str:
        """查账单用的 id。

        V5 的账单按每轮用户消息的 session_id（就是 ``user_message_id``，
        ``m_`` 开头）统计；用 conversation_id 查不到记录，会被当成未结算
        并退回估算。
        """

        if self.protocol == "v5" and self.user_message_id:
            return self.user_message_id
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


def wire_bytes(body: Mapping[str, Any]) -> bytes:
    """请求体序列化成实际发出的 UTF-8 字节。

    输出与 ``json.dumps(...).encode("utf-8")`` 完全一致。这里逐段编码再
    拼接：json.dumps 会同时持有分段列表、整段字符串和编码后的字节，大上下文
    时发送瞬间的占用是请求体的四倍以上。
    """

    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))
    return b"".join(part.encode("utf-8") for part in encoder.iterencode(body))


# 分块加密的块大小
_SEAL_STEP = 3 * 256 * 1024


def encrypt_body(plain: bytes, *, pin: bytes, at: int) -> bytes:
    nonce = os.urandom(12)
    key = _mask_key(master_key(), pin)
    aad = str(at).encode("ascii")
    # 结果是 Base64 字节，调用方原样发出。分块加密并直接写进按最终长度分配的
    # 缓冲区：整块加密、再拼接、再编码，会同时存在四五份与请求体同量级的副本。
    encryptor = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    encryptor.authenticate_additional_data(aad)
    raw = bytearray(len(plain) + 28)
    raw[:12] = nonce
    for start in range(0, len(plain), _SEAL_STEP):
        piece = encryptor.update(plain[start : start + _SEAL_STEP])
        raw[12 + start : 12 + start + len(piece)] = piece
    # 认证标签：旧版 cryptography 由 finalize() 返回，新版放在 encryptor.tag 上
    tag = encryptor.finalize() or getattr(encryptor, "tag", None) or b""
    if len(tag) != 16:
        # 与两种已知行为都不符：退回整块加密，保证发出的内容不变
        sealed = AESGCM(key).encrypt(nonce, plain, aad)
        return base64.b64encode(nonce + sealed)
    raw[12 + len(plain) :] = tag
    return base64.b64encode(raw)


def _forget_body(request: httpx.Request) -> None:
    """请求发出后清掉挂在请求对象上的请求体。

    响应对象会一直引用这个请求对象，直到流式输出结束；请求体不清，整段
    加密后的内容就会随每个进行中的请求驻留。只动请求体，请求头等不变。
    """

    try:
        # httpx 0.28 起这是属性，赋值时会把缓存的请求体一并换掉
        request.stream = httpx.ByteStream(b"")
    except (AttributeError, TypeError):
        pass
    if getattr(request, "_content", None) is not None:
        # 旧版 httpx 的 stream 只是普通属性，缓存的请求体要单独清
        request._content = b""  # noqa: SLF001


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
) -> dict[str, Any]:
    # 与请求头一致：版本跟随全局设置，不读账号设备档案。
    ide_version = getattr(config, "ide_version", "") or "3.4.38"
    # 官方客户端：conversation_id 整个会话不变，session_id 每个任务新建，
    # user_input.id 等于 session_id。
    session_id = session_id or conversation_id
    # 官方客户端的图片写法是先上传拿编号，消息里只留 image_id
    messages: list[dict[str, Any]] = [{"type": "text", "text_content": prompt}]
    for image_id in image_ids or []:
        if image_id:
            messages.append({"type": "image", "image_id": image_id})
    # query 和 render_context.variables.input 都带 user 输入；大上下文时把
    # query 截成短预览，避免同一段长文本在请求体里重复三份（模型实际读取
    # variables.input，实测截短 query 不影响提示词和工具调用）。
    query_text = (
        prompt[:200]
        if len(prompt) > 16000
        else prompt
    )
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
                [{"type": "text", "data": {"content": query_text}}], ensure_ascii=False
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
        "history_id_list": [],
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


def read_tool_result_entry() -> dict[str, Any]:
    """读取被回灌上限截断的 V3 工具结果全文分段。"""

    return {
        "name": READ_TOOL_RESULT_NAME,
        "description": (
            "当某条工具结果因过长被截断（正文里有省略提示）时，按 offset/limit "
            "分段读取该工具调用保存的完整结果。tool_call_id 取省略提示中的调用 id，"
            "offset 为字符偏移，limit 为本次最多返回的字符数（默认 4000）。"
        ),
        "input_schema": json.dumps(
            {
                "type": "object",
                "properties": {
                    "tool_call_id": {"type": "string"},
                    "offset": {"type": "integer"},
                    "limit": {"type": "integer"},
                },
                "required": ["tool_call_id"],
            },
            ensure_ascii=False,
        ),
    }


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


# 回灌通道（commit_toolcall_result）里，上游只保留单条工具结果的前约 1.7 万
# 【字节】，超出的部分静默丢弃、没有任何标记。截断按字节算：实测 ASCII
# 1.65 万字符可见、1.8 万起看不到；纯中文 1.65 万字符（约 4.9 万字节）看不到，
# 5500 字（约 1.6 万字节）能看到。旧上限按字符记成 1.9 万，中文结果只能留下
# 前一半，后半段连「被截断」的提示都到不了模型手里。
# 与其让上游在任意位置硬切，不如网关先按「头 + 尾 + 明确标记」截断：模型知道
# 内容不全，可以用更小的范围分段重读。总量留出余量，保证标记本身不会被上游
# 二次切掉。
TOOL_RESULT_LIMIT_BYTES = 15000
TOOL_RESULT_HEAD_BYTES = 10000
TOOL_RESULT_TAIL_BYTES = 4000


def clip_tool_result(text: str, *, call_id: str = "") -> str:
    """单条工具结果超过回灌通道上限时的截断，保留头尾并说明省略了多少。

    按字节计量（上游按字节截），但始终切在字符边界上，不会留下半个字。
    """

    if len(text.encode("utf-8")) <= TOOL_RESULT_LIMIT_BYTES:
        return text
    head = _cut_bytes(text, TOOL_RESULT_HEAD_BYTES)
    tail = _cut_bytes(text[::-1], TOOL_RESULT_TAIL_BYTES)[::-1]
    omitted = len(text) - len(head) - len(tail)
    target = (
        f"（tool_call_id={call_id}）" if call_id else "（tool_call_id 用当前工具调用 id）"
    )
    marker = (
        f"\n\n...[工具结果过长，中间已省略 {omitted} 字符（原文共 {len(text)} 字符）。"
        f"上面是开头，下面是结尾；需要中间内容时请调用 {READ_TOOL_RESULT_NAME} 工具"
        f"{target}，配合 offset/limit 分段读取，不要假设上面就是全部]...\n\n"
    )
    return head + marker + tail


def _cut_bytes(text: str, limit: int) -> str:
    """取字符串的前 limit 字节，且不切在某个字符的中间。"""

    if len(text.encode("utf-8")) <= limit:
        return text
    raw = text.encode("utf-8")[:limit]
    # 丢掉末尾不完整的多字节序列：decode(errors="ignore") 只会去掉残缺部分
    return raw.decode("utf-8", errors="ignore")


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
        raw_text = _text_of(contents.get(call_id, ""))
        text = clip_tool_result(raw_text, call_id=call_id)
        result = {
            "toolcall_id": call_id,
            "toolcall_name": str(item.get("name") or ""),
            "toolcall_resp": tool_result_payload(text, is_error=is_error),
            "toolcall_status": "failed" if is_error else "success",
            "is_truncated": text != raw_text,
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

def _request_clock() -> tuple[int, int]:
    """同一次取时得到的秒与毫秒：秒用于加密与 X-Requested-At，毫秒给 x-requested-at-ms。"""
    now = time.time()
    at = int(now)
    return at, at * 1000 + int((now - at) * 1000)


def _headers(
    config: Any,
    token: str,
    user_id: str,
    device: Any,
    pin: str,
    at: int,
    *,
    at_ms: Optional[int] = None,
) -> dict[str, str]:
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
    merged["x-app-version"] = str(getattr(config, "ide_version", "") or "3.4.38")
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
    # 官方客户端 3.4.32 起同时带毫秒时间戳（harness cloud-api shared/headers.rs）
    if at_ms is not None:
        merged["x-requested-at-ms"] = str(at_ms)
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


_STREAM_PAYLOAD_EVENTS = frozenset(
    {
        "output",
        "thought",
        "tool_call",
        "tool_call_start",
        "tool_call_delta",
        "tool_call_done",
        "text_delta",
        "reasoning_delta",
        "done",
        "task_completion",
        "chat_done",
        "turn_completion",
        "workflow_finish",
        "request_completion",
        "error",
        "content_security",
    }
)


def _is_stream_payload(event: Mapping[str, Any]) -> bool:
    return str(event.get("event") or "") in _STREAM_PAYLOAD_EVENTS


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


async def stream_native(
    config: Any,
    token: str,
    user_id: str,
    device: Any,
    body: Mapping[str, Any] | bytes,
    path: str,
    *,
    transport: Any = None,
    client: Optional[httpx.AsyncClient] = None,
    retries: Optional[int] = None,
) -> AsyncIterator[dict[str, Any]]:
    """发送原生请求并逐事件产出。

    ``body`` 可以是已经序列化好的字节：多轮重发同一份请求体时，调用方只保留
    这份字节，不必留着整个结构。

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
    if retries is None:
        retries = retry_count(config) if path == CREATE_PATH else 0
    response: Optional[httpx.Response] = None
    try:
        # 序列化只做一次：重试只换时间戳和 pin 重新加密。
        plain = body if isinstance(body, bytes) else wire_bytes(body)
        body = None  # 请求体此后用不上，尽早放掉
        for attempt in range(retries + 1):
            at, at_ms = _request_clock()
            pin_bytes = os.urandom(8)
            pin = pin_bytes.hex()
            encrypted = encrypt_body(plain, pin=pin_bytes, at=at)
            headers = _headers(config, token, user_id, device, pin, at, at_ms=at_ms)
            if path.startswith("/api/agent/v5/"):
                trae_request_id = "req_" + uuid.uuid4().hex
                headers["x-trae-request-id"] = trae_request_id
                headers["Accept"] = "text/event-stream"
                CURRENT_TRAE_REQUEST_ID.set(trae_request_id)
            response = None
            failure = ""
            # 主地址声明不支持这个接口：属于路由不兼容，重试同样是 404
            route_missing = False
            for index, url in enumerate(urls):
                request = client.build_request(
                    "POST", url, headers=headers, content=encrypted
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

            # 请求体已经发完，而这个协程要活到整段流式输出结束：实际发出的
            # 内容从此用不上，留着会随并发成倍驻留。
            _forget_body(request)
            encrypted = b""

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
                # 首字/调用或错误事件一到就放行，不再为了凑满 3 个事件
                # 继续等下一帧，降低首个流式事件的等待时间。
                if _is_stream_payload(event):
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
            # 不会再重试，序列化结果也可以放了。
            plain = b""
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
        # 大请求用过的缓冲区已经放掉，把堆里的空闲页还给系统
        release_free_heap()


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
    参数本身仍等整轮结束一起下发。默认关闭：调用只在参数收齐后整段下发。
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
            # 状态原因要保留业务码：账号页直接展示「异常（4011）」等，
            # 否则只剩 HTTP 502，分不清设备限流还是上游故障。
            message = error_message_with_code(message, code)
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
                    message, status_code=503, account_fault=False, code=code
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
        if name in {"history", "missing_history"}:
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
            # 客户端拼出错乱 JSON，所以参数一律留到 flush 时整段发出。
            #
            # 调用头默认不发（闭环下发）：首帧快照常是 "{}"，按「快照已是合法
            # 对象」发头会让客户端先拿到空参数的调用，而参数要等整轮结束才
            # 补上；参数被截断时这条调用会被丢弃，提前发的头还会让客户端拿着
            # 空参数去执行工具。
            #
            # early_header 打开后放宽为「工具名一确定就发头」：参数生成期间
            # 客户端至少能看到正在调用哪个工具，不再整段空白。内置子代理的参数
            # 是分片补丁，patch 中途不完整，同样不提前发头。没有客户端实现的
            # 内置工具也不发：这条调用可能由网关代答，不会交到客户端手里。
            # 包裹工具（run_mcp 之类）先从半截参数里取真实工具名，取到就提前发头。
            resolved = partial_client_tool(
                tool_name, str(item.get("arguments") or ""), back_map
            )
            if (
                call_id not in started
                and early_header
                and resolved
                and not builtin_subagent
                and _is_client_tool(resolved, back_map, subagent)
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

def _row_value(row: Any, name: str) -> Any:
    """按列名取值；测试里手搭的行可能缺列，缺了当作空值。"""

    try:
        return row[name]
    except (IndexError, KeyError):
        return None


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
    protocol: str = "v3"
    context_id: str = ""
    user_message_id: str = ""
    history_ids: list[str] = field(default_factory=list)
    histories: list[dict[str, Any]] = field(default_factory=list)
    auto_results: list[dict[str, Any]] = field(default_factory=list)
    after_compaction: bool = False
    # 同一段对话的族号（与模型无关）和这条会话所属的模型
    family: str = ""
    model: str = ""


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
        try:
            history_ids = json.loads(row["history_ids"] or "[]")
        except (ValueError, IndexError):
            history_ids = []
        try:
            histories = json.loads(row["histories"] or "[]")
        except (ValueError, IndexError):
            histories = []
        try:
            auto_results = json.loads(row["auto_results"] or "[]")
        except (ValueError, IndexError):
            auto_results = []
        return NativeSession(
            conversation_key=row["conversation_key"],
            conversation_id=row["conversation_id"],
            task_id=row["task_id"],
            agent_run_id=row["agent_run_id"],
            account_id=row["account_id"],
            request_seq=int(row["request_seq"] or 1),
            pending=pending if isinstance(pending, list) else [],
            updated_at=int(row["updated_at"] or 0),
            protocol=str(row["protocol"] or "v3"),
            context_id=str(row["context_id"] or ""),
            user_message_id=str(row["user_message_id"] or ""),
            history_ids=history_ids if isinstance(history_ids, list) else [],
            histories=histories if isinstance(histories, list) else [],
            auto_results=auto_results if isinstance(auto_results, list) else [],
            after_compaction=bool(row["after_compaction"]),
            family=str(_row_value(row, "family") or ""),
            model=str(_row_value(row, "model") or ""),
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

    def list_family(self, family: str) -> list[NativeSession]:
        """同一段对话（与模型无关）留下的会话，最近用过的在前。"""

        if not family:
            return []
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM native_sessions WHERE family = ? "
                "ORDER BY updated_at DESC, rowid DESC",
                (family,),
            ).fetchall()
        return [self._row(row) for row in rows]

    def save(self, session: NativeSession) -> None:
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO native_sessions(conversation_key, conversation_id, "
                "task_id, agent_run_id, account_id, request_seq, pending, updated_at, "
                "protocol, context_id, user_message_id, history_ids, histories, "
                "auto_results, after_compaction, family, model) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(conversation_key, conversation_id) "
                "DO UPDATE SET task_id=excluded.task_id, "
                "agent_run_id=excluded.agent_run_id, account_id=excluded.account_id, "
                "request_seq=excluded.request_seq, pending=excluded.pending, "
                "updated_at=excluded.updated_at, protocol=excluded.protocol, "
                "context_id=excluded.context_id, "
                "user_message_id=excluded.user_message_id, "
                "history_ids=excluded.history_ids, histories=excluded.histories, "
                "auto_results=excluded.auto_results, "
                "after_compaction=excluded.after_compaction, "
                "family=excluded.family, model=excluded.model",
                (
                    session.conversation_key,
                    session.conversation_id,
                    session.task_id,
                    session.agent_run_id,
                    session.account_id,
                    int(session.request_seq),
                    json.dumps(session.pending, ensure_ascii=False),
                    int(time.time()),
                    session.protocol or "v3",
                    session.context_id,
                    session.user_message_id,
                    json.dumps(session.history_ids, ensure_ascii=False),
                    json.dumps(session.histories, ensure_ascii=False),
                    json.dumps(session.auto_results, ensure_ascii=False),
                    1 if session.after_compaction else 0,
                    session.family or "",
                    session.model or "",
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


def state_is_fresh(state: Any, ttl: int, now: Optional[int] = None) -> bool:
    """会话状态是否还值得续接；ttl <= 0 表示不限制。"""

    if ttl <= 0:
        return True
    updated = int(getattr(state, "updated_at", 0) or 0)
    if updated <= 0:
        # 老记录没有时间戳：按可用处理，避免升级后集体断掉续接
        return True
    return (now or int(time.time())) - updated <= ttl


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


def error_message_with_code(message: Any, code: Any) -> str:
    """把上游业务码附在错误文本里，方便账号状态和日志直接识别。"""

    text = str(message or "").strip()
    raw_code = str(code or "").strip()
    if not raw_code:
        return text
    lowered = text.lower()
    if (
        f"code {raw_code}".lower() in lowered
        or f"error {raw_code}".lower() in lowered
        or f"code={raw_code}".lower() in lowered
    ):
        return text
    if not text:
        return f"upstream error (code {raw_code})"
    return f"{text} (code {raw_code})"


def error_is_account_fault(code: Any, message: Any) -> bool:
    """上游 error 事件该不该算到账号头上；算才冷却、才换号重放。"""

    if str(code or "") in NON_ACCOUNT_ERROR_CODES:
        return False
    lowered = str(message or "").lower()
    return not any(marker in lowered for marker in NON_ACCOUNT_ERROR_MARKERS)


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


def followup_user_messages(
    session: Optional[NativeSession], messages: Iterable[Mapping[str, Any]]
) -> list[Mapping[str, Any]]:
    """工具结果之后追加的用户消息；追加的内容里还有别的角色时返回空列表。

    V5 的续接请求可以同时带工具结果和新的用户消息，这样的轮次不必整段重放。
    追加的内容里出现助手或系统消息时（客户端重排过历史），和上游已有的上下文
    对不上，只能整段重放。
    """

    if session is None or not session.pending:
        return []
    pending_ids = {str(item.get("id") or "") for item in session.pending}
    seen_tool = False
    tail: list[Mapping[str, Any]] = []
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        role = str(message.get("role") or "user").lower()
        if role == "tool":
            if str(message.get("tool_call_id") or "") in pending_ids:
                seen_tool = True
            continue
        if not seen_tool:
            continue
        if role != "user":
            return []
        if _has_payload(message.get("content")):
            tail.append(message)
    return tail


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
