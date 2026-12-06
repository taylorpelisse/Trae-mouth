"""Anthropic Messages API 兼容层（``/v1/messages``）。

这里只做协议翻译：请求转成网关现有的 ``ChatRequest``，响应再编码回
Anthropic 事件；选号、渠道、原生工具、账单全部复用
``/v1/chat/completions``，不重复实现。

暂不输出 ``thinking`` 块：Anthropic 的 thinking 需要随内容回传签名，上游
没有对应值，缺签名会被客户端拒绝；入站请求里的 ``thinking`` 也忽略。
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any, AsyncIterator, Mapping, Optional

from fastapi.responses import JSONResponse, Response, StreamingResponse

_STOP_REASONS = {
    "tool_calls": "tool_use",
    "length": "max_tokens",
    "content_filter": "end_turn",
    "stop": "end_turn",
}

_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    500: "api_error",
    502: "api_error",
    503: "overloaded_error",
    504: "api_error",
}


def error_payload(status_code: int, message: str) -> dict[str, Any]:
    return {
        "type": "error",
        "error": {
            "type": _ERROR_TYPES.get(status_code, "api_error"),
            "message": message,
        },
    }


def _sse(event: str, data: Mapping[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


# ---------------------------------------------------------------------------
# 请求：Anthropic → OpenAI ChatRequest


def _system_text(system: Any) -> str:
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        parts = [
            str(block.get("text") or "")
            for block in system
            if isinstance(block, Mapping) and block.get("type") == "text"
        ]
        return "\n".join(part for part in parts if part)
    return ""


def _image_part(block: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    source = block.get("source")
    if not isinstance(source, Mapping):
        return None
    source_type = str(source.get("type") or "")
    if source_type == "base64" and source.get("data"):
        media = str(source.get("media_type") or "image/png")
        url = f"data:{media};base64,{source.get('data')}"
        return {"type": "image_url", "image_url": {"url": url}}
    if source_type == "url" and source.get("url"):
        return {"type": "image_url", "image_url": {"url": str(source["url"])}}
    return None


def _content_block(block: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    block_type = str(block.get("type") or "")
    if block_type == "text":
        return {"type": "text", "text": str(block.get("text") or "")}
    if block_type == "image":
        return _image_part(block)
    if block_type == "document":
        source = block.get("source")
        if not isinstance(source, Mapping):
            return None
        if source.get("type") == "text":
            return {"type": "text", "text": str(source.get("data") or "")}
        if source.get("type") == "base64" and source.get("data"):
            media = str(source.get("media_type") or "application/pdf")
            return {
                "type": "file",
                "file": {
                    "filename": str(block.get("title") or "document"),
                    "file_data": f"data:{media};base64,{source.get('data')}",
                },
            }
    return None


def _blocks_to_content(parts: list[dict[str, Any]]) -> Any:
    if parts and all(part.get("type") == "text" for part in parts):
        return "\n".join(str(part.get("text") or "") for part in parts)
    return parts


def _tool_result_content(content: Any) -> Any:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return "" if content is None else str(content)
    parts = [
        part
        for block in content
        if isinstance(block, Mapping)
        for part in [_content_block(block)]
        if part is not None
    ]
    return _blocks_to_content(parts)


def _assistant_message(content: list[Any]) -> Optional[dict[str, Any]]:
    texts: list[str] = []
    calls: list[dict[str, Any]] = []
    for block in content:
        if not isinstance(block, Mapping):
            continue
        block_type = str(block.get("type") or "")
        if block_type == "text":
            texts.append(str(block.get("text") or ""))
        elif block_type == "tool_use":
            name = str(block.get("name") or "")
            if not name:
                continue
            arguments = block.get("input")
            if not isinstance(arguments, Mapping):
                arguments = {}
            calls.append(
                {
                    "id": str(block.get("id") or ""),
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(
                            arguments, ensure_ascii=False, separators=(",", ":")
                        ),
                    },
                }
            )
    if not texts and not calls:
        return None
    message: dict[str, Any] = {
        "role": "assistant",
        "content": "\n".join(texts) if texts else None,
    }
    if calls:
        message["tool_calls"] = calls
    return message


def _to_messages(body: Mapping[str, Any]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    system = _system_text(body.get("system"))
    if system:
        messages.append({"role": "system", "content": system})
    for item in body.get("messages") or []:
        if not isinstance(item, Mapping):
            continue
        role = str(item.get("role") or "user").lower()
        content = item.get("content")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            continue
        if role == "assistant":
            message = _assistant_message(content)
            if message is not None:
                messages.append(message)
            continue
        pending: list[dict[str, Any]] = []
        for block in content:
            if not isinstance(block, Mapping):
                continue
            if str(block.get("type") or "") == "tool_result":
                if pending:
                    messages.append(
                        {"role": role, "content": _blocks_to_content(pending)}
                    )
                    pending = []
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(block.get("tool_use_id") or ""),
                        "content": _tool_result_content(block.get("content")),
                    }
                )
            else:
                part = _content_block(block)
                if part is not None:
                    pending.append(part)
        if pending:
            messages.append({"role": role, "content": _blocks_to_content(pending)})
    return messages


def _to_tools(body: Mapping[str, Any]) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    for tool in body.get("tools") or []:
        if not isinstance(tool, Mapping):
            continue
        name = str(tool.get("name") or "").strip()
        schema = tool.get("input_schema")
        # 服务端内置工具（web_search 等）没有 input_schema，网关也没有
        # 对应的执行通道，跳过即可。
        if not name or not isinstance(schema, Mapping):
            continue
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": str(tool.get("description") or ""),
                    "parameters": schema,
                },
            }
        )
    return tools


def _to_tool_choice(value: Any) -> tuple[Any, Optional[bool]]:
    if isinstance(value, str):
        return {"auto": "auto", "any": "required", "none": "none"}.get(
            value.lower(), "auto"
        ), None
    if not isinstance(value, Mapping):
        return None, None
    choice_type = str(value.get("type") or "").lower()
    parallel = False if value.get("disable_parallel_tool_use") else None
    if choice_type == "any":
        return "required", parallel
    if choice_type == "none":
        return "none", parallel
    if choice_type == "tool":
        name = str(value.get("name") or "").strip()
        if name:
            return {"type": "function", "function": {"name": name}}, parallel
    return "auto", parallel


def to_chat_request(body: Mapping[str, Any]) -> dict[str, Any]:
    """Anthropic Messages 请求转成网关的 ChatRequest 字段。"""

    payload: dict[str, Any] = {
        "model": str(body.get("model") or ""),
        "messages": _to_messages(body),
        "stream": bool(body.get("stream")),
    }
    tools = _to_tools(body)
    if tools:
        payload["tools"] = tools
        choice, parallel = _to_tool_choice(body.get("tool_choice"))
        if choice is not None:
            payload["tool_choice"] = choice
        if parallel is not None:
            payload["parallel_tool_calls"] = parallel
    return payload


# ---------------------------------------------------------------------------
# count_tokens：本地估算，不建上游会话
#
# 客户端用这个值判断上下文余量，低估会让 Claude Code 之类以为窗口还很空、
# 继续发超限请求。英文按 4 字符 ≈ 1 token，中日韩字符接近 1 字 1 token。

_WIDE_RE = re.compile(
    "["
    "\u1100-\u115f"  # 谚文字母
    "\u2e80-\u303e"  # CJK 部首与标点
    "\u3041-\u33ff"  # 假名与 CJK 兼容字符
    "\u3400-\u4dbf"  # CJK 扩展 A
    "\u4e00-\u9fff"  # CJK 统一表意
    "\ua000-\ua4cf"  # 彝文
    "\uac00-\ud7a3"  # 谚文音节
    "\uf900-\ufaff"  # CJK 兼容表意
    "\ufe30-\ufe4f"  # CJK 兼容形式
    "\uff00-\uff60"  # 全角形式
    "\uffe0-\uffe6"
    "\U00020000-\U0003fffd"  # CJK 扩展 B 及以上
    "]"
)


def is_wide_char(char: str) -> bool:
    """单个字符是否按 1 token 估算（中日韩等宽字符）。"""

    return bool(char) and bool(_WIDE_RE.match(char))


def estimate_text_tokens(text: str) -> int:
    """按字符宽度估算 token：宽字符 1 字 1 token，其余 4 字符 1 token。"""

    if not text:
        return 0
    wide = len(_WIDE_RE.findall(text))
    return wide + (len(text) - wide + 3) // 4


def _content_tokens(content: Any) -> int:
    if isinstance(content, str):
        return estimate_text_tokens(content)
    if isinstance(content, Mapping):
        # 消息对象自身（role + content）或 tool_result 的包装层，继续展开。
        if "content" in content:
            return _content_tokens(content.get("content"))
        return estimate_text_tokens(json.dumps(content, ensure_ascii=False))
    if not isinstance(content, list):
        return 0
    total = 0
    for block in content:
        if isinstance(block, str):
            total += estimate_text_tokens(block)
            continue
        if not isinstance(block, Mapping):
            continue
        block_type = str(block.get("type") or "")
        if not block_type and "content" in block:
            # 消息对象（role + content）包在列表里：继续展开正文。
            total += _content_tokens(block.get("content"))
        elif block_type == "image":
            # 图片按固定估算，不解析二进制
            total += 4000
        elif block_type == "tool_use":
            total += estimate_text_tokens(str(block.get("name") or ""))
            total += estimate_text_tokens(
                json.dumps(block.get("input") or {}, ensure_ascii=False)
            )
        elif block_type == "tool_result":
            total += _content_tokens(block.get("content"))
        else:
            total += estimate_text_tokens(str(block.get("text") or ""))
    return total


def estimate_tokens(body: Mapping[str, Any]) -> int:
    tokens = estimate_text_tokens(_system_text(body.get("system")))
    tokens += _content_tokens(body.get("messages"))
    for tool in body.get("tools") or []:
        if not isinstance(tool, Mapping):
            continue
        tokens += estimate_text_tokens(str(tool.get("name") or ""))
        tokens += estimate_text_tokens(str(tool.get("description") or ""))
        tokens += estimate_text_tokens(
            json.dumps(tool.get("input_schema") or {}, ensure_ascii=False)
        )
    return max(1, tokens)


# ---------------------------------------------------------------------------
# 响应：OpenAI → Anthropic

def _usage_payload(raw: Any) -> dict[str, Any]:
    usage = raw if isinstance(raw, Mapping) else {}
    prompt = int(usage.get("prompt_tokens") or 0)
    cached = 0
    for key in ("cache_read_input_tokens", "prompt_cache_hit_tokens"):
        value = usage.get(key)
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and value > 0
        ):
            cached = max(cached, int(value))
    details = usage.get("prompt_tokens_details")
    if isinstance(details, Mapping):
        value = details.get("cached_tokens")
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and value > 0
        ):
            cached = max(cached, int(value))
    cached = min(prompt, cached)
    payload: dict[str, Any] = {
        # Anthropic 的 input_tokens 只算未命中缓存的部分：
        # 总输入 = input_tokens + cache_creation_input_tokens + cache_read_input_tokens
        "input_tokens": max(0, prompt - cached),
        "output_tokens": int(usage.get("completion_tokens") or 0),
        "cache_creation_input_tokens": int(
            usage.get("cache_creation_input_tokens") or 0
        ),
        "cache_read_input_tokens": cached,
        "service_tier": "standard",
    }
    completion_details = usage.get("completion_tokens_details")
    if isinstance(completion_details, Mapping):
        thinking = completion_details.get("reasoning_tokens")
        if isinstance(thinking, (int, float)) and thinking > 0:
            payload["output_tokens_details"] = {"thinking_tokens": int(thinking)}
    return payload


def _forward_headers(response: Response) -> dict[str, str]:
    """保留上游的排障头（账号、会话、请求 ID），只去掉响应体相关字段。"""

    skip = {"content-length", "content-type", "transfer-encoding", "connection"}
    return {
        key: value
        for key, value in response.headers.items()
        if key.lower() not in skip
    }

class AnthropicStreamEncoder:
    """把 OpenAI 流式 chunk 编码成 Anthropic SSE 事件。

    thinking 暂不下发：上游没有签名，回传会被客户端拒绝。
    """

    def __init__(self, model: str, *, max_tokens: int = 0) -> None:
        self.model = model
        self.message_id = "msg_" + uuid.uuid4().hex[:24]
        self.started = False
        self.block_index = -1
        self.open_index = -1
        self.open_kind = ""
        self.tool_blocks: dict[Any, int] = {}
        self.finish_reason = ""
        self.usage: dict[str, Any] = {}
        self.failed = ""
        # 客户端声明的输出上限：上游不读 ``max_tokens``，这里按估算截断
        # 下游可见内容，并把 stop_reason 标成 max_tokens。
        self.max_tokens = max(0, int(max_tokens or 0))
        self.output_tokens = 0
        self.truncated = False

    def start(self) -> list[str]:
        if self.started:
            return []
        self.started = True
        return [
            _sse(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": self.message_id,
                        "type": "message",
                        "role": "assistant",
                        "model": self.model,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 0,
                            "service_tier": "standard",
                        },
                    },
                },
            )
        ]

    def _close_block(self, out: list[str]) -> None:
        if self.open_index < 0:
            return
        out.append(
            _sse(
                "content_block_stop",
                {"type": "content_block_stop", "index": self.open_index},
            )
        )
        self.open_index = -1
        self.open_kind = ""

    def _ensure_text(self, out: list[str]) -> None:
        if self.open_kind == "text":
            return
        self._close_block(out)
        self.block_index += 1
        self.open_index = self.block_index
        self.open_kind = "text"
        out.append(
            _sse(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": self.open_index,
                    "content_block": {"type": "text", "text": ""},
                },
            )
        )

    def _feed_text(self, text: str) -> list[str]:
        if self.max_tokens and self.output_tokens >= self.max_tokens:
            self.truncated = True
            return []
        self.output_tokens += estimate_text_tokens(text)
        if self.max_tokens and self.output_tokens > self.max_tokens:
            self.truncated = True
        out: list[str] = []
        self._ensure_text(out)
        out.append(
            _sse(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": self.open_index,
                    "delta": {"type": "text_delta", "text": text},
                },
            )
        )
        return out

    def _feed_tool(self, call: Mapping[str, Any]) -> list[str]:
        out: list[str] = []
        raw_index = call.get("index")
        key = raw_index if isinstance(raw_index, int) else len(self.tool_blocks)
        function = call.get("function")
        function = function if isinstance(function, Mapping) else {}
        block = self.tool_blocks.get(key)
        if block is None:
            name = str(function.get("name") or "")
            call_id = str(call.get("id") or "")
            # 头部两片必须齐（id + 名称）；缺一片就等下一帧。
            if not name or not call_id:
                return out
            self._close_block(out)
            self.block_index += 1
            block = self.block_index
            self.tool_blocks[key] = block
            self.open_index = block
            self.open_kind = "tool"
            out.append(
                _sse(
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": block,
                        "content_block": {
                            "type": "tool_use",
                            "id": call_id,
                            "name": name,
                            "input": {},
                        },
                    },
                )
            )
        arguments = function.get("arguments")
        if isinstance(arguments, str) and arguments:
            out.append(
                _sse(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": block,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": arguments,
                        },
                    },
                )
            )
        return out

    def feed(self, payload: Mapping[str, Any]) -> list[str]:
        out: list[str] = []
        error = payload.get("error")
        if error:
            message = (
                error.get("message") if isinstance(error, Mapping) else str(error)
            )
            self.failed = str(message or "upstream error")
            out.append(_sse("error", error_payload(502, self.failed)))
            return out
        usage = payload.get("usage")
        if isinstance(usage, Mapping):
            self.usage = dict(usage)
        for choice in payload.get("choices") or []:
            if not isinstance(choice, Mapping):
                continue
            delta = choice.get("delta")
            delta = delta if isinstance(delta, Mapping) else {}
            text = delta.get("content")
            if isinstance(text, str) and text:
                out.extend(self._feed_text(text))
            calls = delta.get("tool_calls")
            if isinstance(calls, list):
                for call in calls:
                    if isinstance(call, Mapping):
                        out.extend(self._feed_tool(call))
            reason = choice.get("finish_reason")
            if reason:
                self.finish_reason = str(reason)
        return out

    def finish(self) -> list[str]:
        if self.failed:
            # 错误事件已经是流的终点，不再补 message_delta。
            return []
        out: list[str] = []
        self._close_block(out)
        reason = self.finish_reason or "stop"
        if self.truncated and reason in {"stop", ""}:
            reason = "length"
        stop_reason = _STOP_REASONS.get(reason, "end_turn")
        out.append(
            _sse(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                    "usage": _usage_payload(self.usage),
                },
            )
        )
        out.append(_sse("message_stop", {"type": "message_stop"}))
        return out


def _truncate_to_tokens(text: str, limit: int) -> tuple[str, bool]:
    """按估算 token 截断文本；返回 (文本, 是否截断)。"""

    if limit <= 0 or estimate_text_tokens(text) <= limit:
        return text, False
    wide = 0
    narrow = 0
    out: list[str] = []
    for char in text:
        if _WIDE_RE.match(char):
            wide += 1
        else:
            narrow += 1
        if wide + (narrow + 3) // 4 > limit:
            break
        out.append(char)
    return "".join(out), True


def encode_result(
    result: Mapping[str, Any], model: str, max_tokens: int = 0
) -> dict[str, Any]:
    choices = result.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], Mapping) else {}
    message = choice.get("message")
    message = message if isinstance(message, Mapping) else {}
    content: list[dict[str, Any]] = []
    text = message.get("content")
    clipped = False
    if isinstance(text, str) and text and max_tokens > 0:
        text, clipped = _truncate_to_tokens(text, max_tokens)
    if isinstance(text, str) and text:
        content.append({"type": "text", "text": text})
    for call in message.get("tool_calls") or []:
        if not isinstance(call, Mapping):
            continue
        function = call.get("function")
        function = function if isinstance(function, Mapping) else {}
        name = str(function.get("name") or "")
        if not name:
            continue
        try:
            arguments = json.loads(function.get("arguments") or "{}")
        except ValueError:
            arguments = {}
        if not isinstance(arguments, Mapping):
            arguments = {}
        content.append(
            {
                "type": "tool_use",
                "id": str(call.get("id") or ""),
                "name": name,
                "input": arguments,
            }
        )
    if not content:
        content.append({"type": "text", "text": ""})
    usage = result.get("usage")
    usage = usage if isinstance(usage, Mapping) else {}
    return {
        "id": "msg_" + uuid.uuid4().hex[:24],
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": (
            "max_tokens"
            if clipped and not (content and content[0].get("type") == "tool_use")
            else _STOP_REASONS.get(
                str(choice.get("finish_reason") or "stop"), "end_turn"
            )
        ),
        "stop_sequence": None,
        "usage": _usage_payload(usage),
    }


def _parse_chunks(raw: str) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            payload = json.loads(data)
        except ValueError:
            continue
        if isinstance(payload, Mapping):
            payloads.append(dict(payload))
    return payloads


async def _stream_events(
    response: StreamingResponse, model: str, max_tokens: int = 0
) -> AsyncIterator[str]:
    encoder = AnthropicStreamEncoder(model, max_tokens=max_tokens)
    for event in encoder.start():
        yield event
    iterator = response.body_iterator
    try:
        async for raw in iterator:
            text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
            for payload in _parse_chunks(text):
                for event in encoder.feed(payload):
                    yield event
    finally:
        # 客户端断连时关闭上游流，避免账号 inflight 槽位与连接泄漏
        closer = getattr(iterator, "aclose", None)
        if closer is not None:
            try:
                await closer()
            except RuntimeError:
                pass
    for event in encoder.finish():
        yield event


async def adapt_response(
    response: Response, model: str, *, max_tokens: int = 0
) -> Response:
    """把 /v1/chat/completions 的响应改写成 Anthropic 格式。"""

    headers = _forward_headers(response)
    if isinstance(response, StreamingResponse):
        headers.update({"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        return StreamingResponse(
            _stream_events(response, model, max_tokens),
            media_type="text/event-stream",
            headers=headers,
        )
    payload: Any = {}
    if getattr(response, "body", b""):
        try:
            payload = json.loads(response.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            payload = {}
    if isinstance(payload, Mapping) and payload.get("error"):
        error = payload["error"]
        message = error.get("message") if isinstance(error, Mapping) else str(error)
        return JSONResponse(
            status_code=502, content=error_payload(502, str(message or "upstream error"))
        )
    return JSONResponse(
        content=encode_result(payload, model, max_tokens), headers=headers
    )
