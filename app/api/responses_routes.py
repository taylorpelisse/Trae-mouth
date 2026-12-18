"""OpenAI Responses API 兼容层（``/v1/responses``）。

只做协议翻译：``input`` 条目转成网关现有的 ``ChatRequest``，再把 OpenAI 流式
chunk 编码成带类型的 Responses 事件；选号、渠道、原生工具、账单全部复用
``/v1/chat/completions``。

``previous_response_id`` 用进程内缓存保存每轮增量消息（TTL 1 小时、最多
500 条），续轮时沿链还原完整历史；网关本身是单实例，不需要跨进程共享。
Responses 流没有 ``data: [DONE]``，以 ``response.completed`` 作为完成信号。
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any, AsyncIterator, Mapping, Optional

from fastapi.responses import JSONResponse, Response, StreamingResponse

from .anthropic_routes import estimate_text_tokens, is_wide_char

_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
}


def error_payload(status_code: int, message: str) -> dict[str, Any]:
    return {
        "error": {
            "message": message,
            "type": _ERROR_TYPES.get(status_code, "api_error"),
            "param": None,
            "code": None,
        }
    }


def _sse(event: str, data: Mapping[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _new_id(prefix: str) -> str:
    return prefix + uuid.uuid4().hex[:24]


# ---------------------------------------------------------------------------
# previous_response_id 的历史存储
#
# 进程内保留最近的一份做快速命中；同时写入 SQLite，服务重启后仍能沿链还原。

_db: Any = None


def bind_db(db: Any) -> None:
    """把续轮历史接到 SQLite；未绑定时退回纯进程内存。"""

    global _db
    _db = db


def _db_load(response_id: str, ttl: int) -> Optional[dict[str, Any]]:
    """从 SQLite 读一轮历史；过期的按不存在处理。"""

    if _db is None or not response_id:
        return None
    try:
        with _db.read() as conn:
            row = conn.execute(
                "SELECT * FROM response_history WHERE response_id = ?",
                (response_id,),
            ).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    saved = int(row["created_at"] or 0)
    if ttl > 0 and time.time() - saved > ttl:
        return None
    try:
        messages = json.loads(row["messages"] or "[]")
        assistant = json.loads(row["assistant"] or "{}")
        response = json.loads(row["response"] or "{}")
    except ValueError:
        return None
    if not isinstance(messages, list):
        return None
    return {
        "saved": saved,
        "previous": str(row["previous_id"] or ""),
        "messages": messages,
        "assistant": assistant if isinstance(assistant, dict) and assistant else None,
        "response": response if isinstance(response, dict) and response else None,
        "api_key_id": str(row["api_key_id"] or "") if "api_key_id" in row.keys() else "",
    }


def _db_save(response_id: str, entry: Mapping[str, Any], ttl: int) -> None:
    if _db is None:
        return
    try:
        with _db.tx() as conn:
            conn.execute(
                "INSERT INTO response_history(response_id, previous_id, messages, "
                "assistant, response, created_at, api_key_id) "
                "VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(response_id) DO UPDATE SET previous_id=excluded.previous_id, "
                "messages=excluded.messages, assistant=excluded.assistant, "
                "response=excluded.response, created_at=excluded.created_at, "
                "api_key_id=excluded.api_key_id",
                (
                    response_id,
                    str(entry.get("previous") or ""),
                    json.dumps(entry.get("messages") or [], ensure_ascii=False),
                    json.dumps(entry.get("assistant") or {}, ensure_ascii=False),
                    json.dumps(entry.get("response") or {}, ensure_ascii=False),
                    int(entry.get("saved") or time.time()),
                    str(entry.get("api_key_id") or ""),
                ),
            )
            # 过期记录跟着清：续轮链最长一小时，没必要留着
            conn.execute(
                "DELETE FROM response_history WHERE created_at < ?",
                (int(time.time()) - max(60, ttl),),
            )
    except Exception:
        # 历史只用于续轮，写失败不影响本次响应
        pass


class ResponseHistory:
    """按 response id 保存单轮增量，续轮时沿链还原完整历史。

    每条记录只存本轮新增的消息、助手回复和最终响应对象，不重复保存整段
    对话；长链续轮的内存占用与总消息数成正比，而不是 O(n²)。
    """

    def __init__(
        self, ttl: int = 3600, capacity: int = 500, max_depth: int = 64
    ) -> None:
        self.ttl = ttl
        self.capacity = capacity
        self.max_depth = max_depth
        self._items: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        while self._items:
            oldest = next(iter(self._items))
            entry = self._items[oldest]
            if len(self._items) > self.capacity or now - entry["saved"] > self.ttl:
                self._items.popitem(last=False)
            else:
                break

    def _entry(self, response_id: str, now: float) -> Optional[dict[str, Any]]:
        entry = self._items.get(response_id)
        if entry is None:
            # 进程内没有时回落到 SQLite：服务重启后仍能沿链续轮
            entry = _db_load(response_id, self.ttl)
            if entry is not None:
                self._items[response_id] = entry
                self._prune(now)
            return entry
        if now - entry["saved"] > self.ttl:
            self._items.pop(response_id, None)
            return None
        return entry

    @staticmethod
    def _owned(entry: Mapping[str, Any], api_key_id: str) -> bool:
        """旧记录没有归属时放行；有归属时必须一致，避免跨 Key 续接。"""

        owner = str(entry.get("api_key_id") or "")
        if not owner or not api_key_id:
            return True
        return owner == api_key_id

    def get(
        self, response_id: str, api_key_id: str = ""
    ) -> Optional[list[dict[str, Any]]]:
        """还原该响应之后的完整消息链；链断了按未找到处理。"""

        if not response_id:
            return None
        with self._lock:
            now = time.time()
            chain: list[dict[str, Any]] = []
            seen: set[str] = set()
            current = response_id
            while current:
                if current in seen or len(chain) >= self.max_depth:
                    return None
                seen.add(current)
                entry = self._entry(current, now)
                if entry is None or not self._owned(entry, api_key_id):
                    return None
                chain.append(entry)
                current = str(entry.get("previous") or "")
            messages: list[dict[str, Any]] = []
            for entry in reversed(chain):
                messages.extend(dict(item) for item in entry["messages"])
                assistant = entry.get("assistant")
                if assistant:
                    messages.append(dict(assistant))
            self._items.move_to_end(response_id)
            return messages

    def response(
        self, response_id: str, api_key_id: str = ""
    ) -> Optional[dict[str, Any]]:
        """取某一轮的响应对象，供 ``GET /v1/responses/{id}`` 回查。"""

        if not response_id:
            return None
        with self._lock:
            entry = self._entry(response_id, time.time())
            if entry is None or not self._owned(entry, api_key_id):
                return None
            payload = entry.get("response")
            return dict(payload) if isinstance(payload, Mapping) else None

    def put(
        self,
        response_id: str,
        *,
        previous: str,
        messages: list[dict[str, Any]],
        assistant: Optional[dict[str, Any]],
        response: Optional[Mapping[str, Any]] = None,
        api_key_id: str = "",
    ) -> None:
        if not response_id:
            return
        with self._lock:
            now = time.time()
            self._items[response_id] = {
                "saved": now,
                "previous": previous or "",
                "messages": [dict(item) for item in messages],
                "assistant": dict(assistant) if assistant else None,
                "response": dict(response) if response else None,
                "api_key_id": api_key_id or "",
            }
            self._items.move_to_end(response_id)
            self._prune(now)
        # 同步落盘：重启后 previous_response_id 仍能还原
        _db_save(response_id, self._items[response_id], self.ttl)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


HISTORY = ResponseHistory()


def merge_history(
    history: list[dict[str, Any]], messages: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """把缓存历史和本次 input 合并，去掉客户端重复发送的部分。

    有些客户端同时传 ``previous_response_id`` 和完整历史；直接前置会让
    同一段对话出现两遍、token 翻倍。这里用「历史后缀 == 输入前缀」的
    最长匹配做去重。
    """

    if not history:
        return list(messages)
    if not messages:
        return list(history)
    limit = min(len(history), len(messages))
    for size in range(limit, 0, -1):
        if history[-size:] == messages[:size]:
            return [*history, *messages[size:]]
    return [*history, *messages]


# ---------------------------------------------------------------------------
# 请求：Responses input → OpenAI ChatRequest

def _arguments(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value or {}, ensure_ascii=False, separators=(",", ":"))


def _output_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        texts = [
            str(block.get("text") or "")
            for block in value
            if isinstance(block, Mapping)
            and str(block.get("type") or "") in {"input_text", "output_text", "text"}
        ]
        if texts:
            return "\n".join(texts)
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def _part(block: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    block_type = str(block.get("type") or "")
    if block_type in {"input_text", "output_text", "text"}:
        return {"type": "text", "text": str(block.get("text") or "")}
    if block_type in {"input_image", "image_url"}:
        url = block.get("image_url")
        if isinstance(url, Mapping):
            url = url.get("url")
        if not url:
            url = block.get("url")
        if url:
            return {"type": "image_url", "image_url": {"url": str(url)}}
    return None


def _message(item: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    role = str(item.get("role") or "user").lower()
    if role == "developer":
        role = "system"
    content = item.get("content")
    if isinstance(content, str):
        if not content.strip() and role == "assistant":
            return None
        return {"role": role, "content": content}
    if not isinstance(content, list):
        return None
    parts = [
        part
        for block in content
        if isinstance(block, Mapping)
        for part in [_part(block)]
        if part is not None
    ]
    if not parts:
        return None
    if all(part.get("type") == "text" for part in parts):
        return {
            "role": role,
            "content": "\n".join(str(part.get("text") or "") for part in parts),
        }
    return {"role": role, "content": parts}


def _to_messages(body: Mapping[str, Any]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        messages.append({"role": "system", "content": instructions})
    value = body.get("input")
    if isinstance(value, str):
        if value.strip():
            messages.append({"role": "user", "content": value})
        return messages
    if isinstance(value, Mapping):
        value = [value]
    if not isinstance(value, list):
        return messages

    calls: list[dict[str, Any]] = []

    def flush_calls() -> None:
        nonlocal calls
        if calls:
            messages.append(
                {"role": "assistant", "content": None, "tool_calls": calls}
            )
            calls = []

    for item in value:
        if not isinstance(item, Mapping):
            continue
        item_type = str(item.get("type") or "")
        if item_type in {"function_call", "custom_tool_call"}:
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            # custom_tool_call 的自由文本入参包成对象，续轮时模型仍能看到
            arguments = item.get("arguments")
            if item_type == "custom_tool_call":
                arguments = _arguments({"input": _output_text(item.get("input"))})
            calls.append(
                {
                    "id": str(item.get("call_id") or item.get("id") or ""),
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": _arguments(arguments),
                    },
                }
            )
            continue
        if item_type in {
            "function_call_output",
            "custom_tool_call_output",
            "local_shell_call_output",
        }:
            flush_calls()
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": str(item.get("call_id") or ""),
                    "content": _output_text(item.get("output")),
                }
            )
            continue
        if item_type in {"", "message"} and item.get("role"):
            flush_calls()
            message = _message(item)
            if message is not None:
                messages.append(message)
            continue
        # reasoning、item_reference 等条目上游没有对应表示，直接忽略
    flush_calls()
    return messages


def _custom_tool_description(tool: Mapping[str, Any]) -> str:
    description = str(tool.get("description") or "")
    fmt = tool.get("format")
    if isinstance(fmt, Mapping) and fmt.get("definition"):
        description += "\n\nThe input must follow this format:\n" + str(
            fmt["definition"]
        )
    return description


def _to_tools(body: Mapping[str, Any]) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    for tool in body.get("tools") or []:
        if not isinstance(tool, Mapping):
            continue
        name = str(tool.get("name") or "").strip()
        if not name:
            continue
        tool_type = str(tool.get("type") or "function")
        if tool_type == "custom":
            # Codex 的 apply_patch / shell 是自由文本入参；上游只认 JSON 对象，
            # 这里包成 {"input": "..."} 的等价函数，出站再还原成
            # custom_tool_call，否则这些工具会被整条丢掉。
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": _custom_tool_description(tool),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "input": {
                                    "type": "string",
                                    "description": "Raw tool input text.",
                                }
                            },
                            "required": ["input"],
                        },
                    },
                }
            )
            continue
        if tool_type != "function":
            # web_search 等内置工具网关没有执行通道，跳过
            continue
        parameters = tool.get("parameters")
        if not isinstance(parameters, Mapping):
            parameters = {"type": "object", "properties": {}}
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": str(tool.get("description") or ""),
                    "parameters": parameters,
                },
            }
        )
    return tools


def custom_tool_names(body: Mapping[str, Any]) -> set[str]:
    """本次请求声明为 ``custom`` 的工具名，出站时要还原成 custom_tool_call。"""

    names: set[str] = set()
    for tool in body.get("tools") or []:
        if not isinstance(tool, Mapping):
            continue
        if str(tool.get("type") or "function") != "custom":
            continue
        name = str(tool.get("name") or "").strip()
        if name:
            names.add(name)
    return names


def _to_tool_choice(value: Any) -> Any:
    if isinstance(value, str):
        lowered = value.strip().lower()
        return lowered if lowered in {"auto", "none", "required"} else None
    if not isinstance(value, Mapping):
        return None
    choice_type = str(value.get("type") or "").lower()
    if choice_type in {"function", "custom"}:
        name = str(value.get("name") or "").strip()
        if name:
            return {"type": "function", "function": {"name": name}}
        return None
    return choice_type if choice_type in {"auto", "none", "required"} else None


def format_instruction(value: Any) -> str:
    """把 ``text.format`` 转成系统提示。

    上游没有 ``response_format`` 通道，只能靠提示词要求模型输出 JSON；
    返回空串表示不需要额外约束。
    """

    if not isinstance(value, Mapping):
        return ""
    fmt = value.get("format")
    if not isinstance(fmt, Mapping):
        return ""
    fmt_type = str(fmt.get("type") or "").lower()
    if fmt_type == "json_schema" and isinstance(fmt.get("schema"), Mapping):
        return (
            "Reply with a single JSON object that matches this JSON Schema. "
            "Do not wrap it in Markdown fences and do not add commentary.\n"
            + json.dumps(fmt["schema"], ensure_ascii=False)
        )
    if fmt_type == "json_object":
        return (
            "Reply with a single JSON object only. "
            "Do not wrap it in Markdown fences and do not add commentary."
        )
    return ""


def to_chat_request(body: Mapping[str, Any]) -> dict[str, Any]:
    """Responses 请求转成网关的 ChatRequest 字段。"""

    messages = _to_messages(body)
    instruction = format_instruction(body.get("text"))
    if instruction:
        # 放在 instructions 之后、对话之前，避免插到用户消息中间
        position = 1 if messages and messages[0].get("role") == "system" else 0
        messages.insert(position, {"role": "system", "content": instruction})
    payload: dict[str, Any] = {
        "model": str(body.get("model") or ""),
        "messages": messages,
        "stream": bool(body.get("stream")),
    }
    tools = _to_tools(body)
    if tools:
        payload["tools"] = tools
        choice = _to_tool_choice(body.get("tool_choice"))
        if choice is not None:
            payload["tool_choice"] = choice
        if body.get("parallel_tool_calls") is not None:
            payload["parallel_tool_calls"] = bool(body["parallel_tool_calls"])
    reasoning = body.get("reasoning")
    if isinstance(reasoning, Mapping):
        effort = str(reasoning.get("effort") or "").strip()
        if effort:
            payload["reasoning_effort"] = effort
    return payload


# ---------------------------------------------------------------------------
# 响应：OpenAI → Responses

def _usage(raw: Any) -> dict[str, Any]:
    usage = raw if isinstance(raw, Mapping) else {}
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    total = int(usage.get("total_tokens") or (prompt + completion))
    details = usage.get("prompt_tokens_details")
    cached = 0
    if isinstance(details, Mapping):
        cached = int(details.get("cached_tokens") or 0)
    reasoning = 0
    completion_details = usage.get("completion_tokens_details")
    if isinstance(completion_details, Mapping):
        reasoning = int(completion_details.get("reasoning_tokens") or 0)
    if not reasoning:
        reasoning = int(usage.get("reasoning_tokens") or 0)
    return {
        "input_tokens": prompt,
        "input_tokens_details": {"cached_tokens": cached},
        "output_tokens": completion,
        "output_tokens_details": {"reasoning_tokens": reasoning},
        "total_tokens": total,
    }


def _status(finish: str) -> tuple[str, Optional[dict[str, Any]]]:
    if finish == "length":
        return "incomplete", {"reason": "max_output_tokens"}
    if finish == "content_filter":
        return "incomplete", {"reason": "content_filter"}
    return "completed", None


def _function_calls(message: Mapping[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for call in message.get("tool_calls") or []:
        if not isinstance(call, Mapping):
            continue
        function = call.get("function")
        function = function if isinstance(function, Mapping) else call
        name = str(function.get("name") or "")
        if not name:
            continue
        calls.append(
            {
                "id": str(call.get("id") or ""),
                "name": name,
                "arguments": _arguments(function.get("arguments")),
            }
        )
    return calls


def _custom_input(arguments: Any) -> str:
    """从 {"input": "..."} 里取出自定义工具的原始文本入参。"""

    parsed: Any = arguments
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
        except ValueError:
            return arguments
    if isinstance(parsed, Mapping):
        value = parsed.get("input")
        if isinstance(value, str):
            return value
        return json.dumps(parsed, ensure_ascii=False) if parsed else ""
    if parsed is None:
        return ""
    return str(parsed)


def _call_item(call: Mapping[str, Any], custom: bool) -> dict[str, Any]:
    if custom:
        return {
            "type": "custom_tool_call",
            "id": _new_id("ctc_"),
            "call_id": call["id"] or _new_id("call_"),
            "name": call["name"],
            "input": _custom_input(call["arguments"]),
            "status": "completed",
        }
    return {
        "type": "function_call",
        "id": _new_id("fc_"),
        "call_id": call["id"] or _new_id("call_"),
        "name": call["name"],
        "arguments": call["arguments"],
        "status": "completed",
    }


def _truncate_output(text: str, limit: int) -> tuple[str, bool]:
    """按估算 token 截断正文；返回 (文本, 是否截断)。"""

    if limit <= 0 or estimate_text_tokens(text) <= limit:
        return text, False
    out: list[str] = []
    used = 0.0
    for char in text:
        step = 1.0 if is_wide_char(char) else 0.25
        if used + step > limit:
            break
        out.append(char)
        used += step
    return "".join(out), True


def encode_result(
    result: Mapping[str, Any],
    model: str,
    *,
    previous_response_id: str = "",
    custom_tools: Optional[set[str]] = None,
    parallel_tool_calls: bool = True,
    max_output_tokens: int = 0,
) -> dict[str, Any]:
    custom_tools = custom_tools or set()
    choices = result.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], Mapping) else {}
    message = choice.get("message")
    message = message if isinstance(message, Mapping) else {}
    output: list[dict[str, Any]] = []
    text = message.get("content")
    clipped = False
    if isinstance(text, str) and text and max_output_tokens > 0:
        text, clipped = _truncate_output(text, max_output_tokens)
    if isinstance(text, str) and text:
        output.append(
            {
                "type": "message",
                "id": _new_id("msg_"),
                "status": "completed",
                "role": "assistant",
                "content": [
                    {"type": "output_text", "text": text, "annotations": []}
                ],
            }
        )
    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        output.insert(
            0,
            {
                "id": _new_id("rs_"),
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": reasoning}],
            },
        )
    for call in _function_calls(message):
        output.append(_call_item(call, call["name"] in custom_tools))
    status, incomplete = _status(str(choice.get("finish_reason") or "stop"))
    if clipped:
        status, incomplete = "incomplete", {"reason": "max_output_tokens"}
    return {
        "id": _new_id("resp_"),
        "object": "response",
        "created_at": int(time.time()),
        "status": status,
        "error": None,
        "incomplete_details": incomplete,
        "model": model,
        "output": output,
        "parallel_tool_calls": parallel_tool_calls,
        "previous_response_id": previous_response_id or None,
        "store": True,
        "usage": _usage(result.get("usage")),
    }


def assistant_message_from_result(result: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """把 chat.completion 里的 assistant 回复转回可重放的消息。"""

    choices = result.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], Mapping) else {}
    message = choice.get("message")
    message = message if isinstance(message, Mapping) else {}
    text = message.get("content")
    calls = _function_calls(message)
    if not isinstance(text, str) or not text:
        text = None
    if not text and not calls:
        return None
    assistant: dict[str, Any] = {"role": "assistant", "content": text}
    if calls:
        assistant["tool_calls"] = [
            {
                "id": call["id"],
                "type": "function",
                "function": {"name": call["name"], "arguments": call["arguments"]},
            }
            for call in calls
        ]
    return assistant


def _merge_arguments(previous: str, fragment: str) -> str:
    """合并工具参数分片。

    上游多数时候发累计快照（"{}" → 完整参数），也可能发真增量；这里
    统一成「当前最完整的参数文本」，避免把快照当成增量拼出错乱 JSON。
    """

    if not previous:
        return fragment
    if fragment.startswith(previous):
        return fragment
    if previous.startswith(fragment):
        return previous
    try:
        json.loads(fragment)
    except ValueError:
        return previous + fragment
    return fragment


class ResponsesStreamEncoder:
    """把 OpenAI 流式 chunk 编码成带类型的 Responses 事件。"""

    def __init__(
        self,
        model: str,
        *,
        previous_response_id: str = "",
        custom_tools: Optional[set[str]] = None,
        parallel_tool_calls: bool = True,
        max_output_tokens: int = 0,
    ) -> None:
        self.model = model
        self.response_id = _new_id("resp_")
        self.created_at = int(time.time())
        self.previous_response_id = previous_response_id
        self.custom_tools = set(custom_tools or ())
        self.parallel_tool_calls = parallel_tool_calls
        self.started = False
        self.failed = False
        self.sequence = 0
        self.text = ""
        self.text_item_id = ""
        self.text_opened = False
        self.text_index = -1
        self.reasoning = ""
        self.reasoning_item_id = ""
        self.reasoning_opened = False
        self.reasoning_index = -1
        self.output: list[tuple[str, Any]] = []
        self.tools: dict[Any, dict[str, Any]] = {}
        self.finish_reason = ""
        self.usage: dict[str, Any] = {}
        # 客户端声明的输出上限：上游不读 max_output_tokens，按估算截断
        # 下游可见内容，并把状态标成 incomplete/max_output_tokens。
        self.max_output_tokens = max(0, int(max_output_tokens or 0))
        self.output_tokens = 0
        self.truncated = False
        self.final_response: Optional[dict[str, Any]] = None

    def _event(self, name: str, payload: Mapping[str, Any]) -> str:
        data: dict[str, Any] = {"type": name, "sequence_number": self.sequence}
        data.update(payload)
        self.sequence += 1
        return _sse(name, data)

    def _response(
        self,
        status: str,
        output: list[dict[str, Any]],
        incomplete: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        return {
            "id": self.response_id,
            "object": "response",
            "created_at": self.created_at,
            "status": status,
            "error": None,
            "incomplete_details": incomplete,
            "model": self.model,
            "output": output,
            "parallel_tool_calls": self.parallel_tool_calls,
            "previous_response_id": self.previous_response_id or None,
            "store": True,
            "usage": None if status == "in_progress" else _usage(self.usage),
        }

    def start(self) -> list[str]:
        if self.started:
            return []
        self.started = True
        return [
            self._event(
                "response.created",
                {"response": self._response("in_progress", [])},
            ),
            self._event(
                "response.in_progress",
                {"response": self._response("in_progress", [])},
            ),
        ]

    def _open_text(self, out: list[str]) -> None:
        if self.text_opened:
            return
        self.text_opened = True
        self.text_item_id = _new_id("msg_")
        self.text_index = len(self.output)
        self.output.append(("text", None))
        out.append(
            self._event(
                "response.output_item.added",
                {
                    "output_index": self.text_index,
                    "item": {
                        "id": self.text_item_id,
                        "type": "message",
                        "status": "in_progress",
                        "role": "assistant",
                        "content": [],
                    },
                },
            )
        )
        out.append(
            self._event(
                "response.content_part.added",
                {
                    "item_id": self.text_item_id,
                    "output_index": self.text_index,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": "", "annotations": []},
                },
            )
        )

    def _feed_reasoning(self, text: str) -> list[str]:
        out: list[str] = []
        if not self.reasoning_opened:
            self.reasoning_opened = True
            self.reasoning_item_id = _new_id("rs_")
            self.reasoning_index = len(self.output)
            self.output.append(("reasoning", None))
            out.append(
                self._event(
                    "response.output_item.added",
                    {
                        "output_index": self.reasoning_index,
                        "item": {
                            "id": self.reasoning_item_id,
                            "type": "reasoning",
                            "summary": [],
                        },
                    },
                )
            )
            out.append(
                self._event(
                    "response.reasoning_summary_part.added",
                    {
                        "item_id": self.reasoning_item_id,
                        "output_index": self.reasoning_index,
                        "summary_index": 0,
                        "part": {"type": "summary_text", "text": ""},
                    },
                )
            )
        self.reasoning += text
        out.append(
            self._event(
                "response.reasoning_summary_text.delta",
                {
                    "item_id": self.reasoning_item_id,
                    "output_index": self.reasoning_index,
                    "summary_index": 0,
                    "delta": text,
                },
            )
        )
        return out

    def _feed_text(self, text: str) -> list[str]:
        if self.max_output_tokens and self.output_tokens >= self.max_output_tokens:
            self.truncated = True
            return []
        self.output_tokens += estimate_text_tokens(text)
        if self.max_output_tokens and self.output_tokens > self.max_output_tokens:
            self.truncated = True
        out: list[str] = []
        self._open_text(out)
        self.text += text
        out.append(
            self._event(
                "response.output_text.delta",
                {
                    "item_id": self.text_item_id,
                    "output_index": self.text_index,
                    "content_index": 0,
                    "delta": text,
                },
            )
        )
        return out

    def _custom_delta(self, item: dict[str, Any]) -> list[str]:
        """自定义工具只能把已完整解析出的 input 增量下发。"""

        arguments = item.get("arguments") or ""
        try:
            parsed = json.loads(arguments)
        except ValueError:
            return []
        if not isinstance(parsed, Mapping):
            return []
        text = parsed.get("input")
        if not isinstance(text, str):
            text = "" if parsed == {} else _custom_input(parsed)
        emitted = int(item.get("emitted_input") or 0)
        if len(text) <= emitted:
            return []
        delta = text[emitted:]
        item["emitted_input"] = len(text)
        item["input"] = text
        if self.max_output_tokens:
            self.output_tokens += estimate_text_tokens(delta)
        return [
            self._event(
                "response.custom_tool_call_input.delta",
                {
                    "item_id": item["id"],
                    "output_index": item["index"],
                    "delta": delta,
                },
            )
        ]

    def _feed_tool(self, call: Mapping[str, Any]) -> list[str]:
        out: list[str] = []
        function = call.get("function")
        function = function if isinstance(function, Mapping) else {}
        raw_index = call.get("index")
        key: Any = (
            raw_index
            if isinstance(raw_index, int)
            else (call.get("id") or len(self.tools))
        )
        item = self.tools.get(key)
        if item is None:
            call_id = str(call.get("id") or "")
            name = str(function.get("name") or "")
            if not name or not call_id:
                return out
            custom = name in self.custom_tools
            item = {
                "id": _new_id("ctc_" if custom else "fc_"),
                "call_id": call_id,
                "name": name,
                "arguments": "",
                "input": "",
                "emitted_input": 0,
                "custom": custom,
                "index": len(self.output),
            }
            self.tools[key] = item
            self.output.append(("tool", key))
            if custom:
                added: dict[str, Any] = {
                    "id": item["id"],
                    "type": "custom_tool_call",
                    "status": "in_progress",
                    "call_id": call_id,
                    "name": name,
                    "input": "",
                }
            else:
                added = {
                    "id": item["id"],
                    "type": "function_call",
                    "status": "in_progress",
                    "call_id": call_id,
                    "name": name,
                    "arguments": "",
                }
            out.append(
                self._event(
                    "response.output_item.added",
                    {"output_index": item["index"], "item": added},
                )
            )
        fragment = function.get("arguments")
        if isinstance(fragment, str) and fragment:
            full = _merge_arguments(item["arguments"], fragment)
            if full != item["arguments"]:
                previous = item["arguments"]
                item["arguments"] = full
                # 参数是累计快照时，给客户端的增量必须是新增的那一段
                delta = full[len(previous) :] if full.startswith(previous) else full
                if delta:
                    if item["custom"]:
                        out.extend(self._custom_delta(item))
                    else:
                        out.append(
                            self._event(
                                "response.function_call_arguments.delta",
                                {
                                    "item_id": item["id"],
                                    "output_index": item["index"],
                                    "delta": delta,
                                },
                            )
                        )
        return out

    def feed(self, payload: Mapping[str, Any]) -> list[str]:
        out: list[str] = []
        if not self.started:
            out.extend(self.start())
        error = payload.get("error")
        if error:
            message = error.get("message") if isinstance(error, Mapping) else str(error)
            self.failed = True
            out.append(
                self._event(
                    "error",
                    {
                        "code": "upstream_error",
                        "message": str(message or "upstream error"),
                        "param": None,
                    },
                )
            )
            return out
        usage = payload.get("usage")
        if isinstance(usage, Mapping):
            self.usage = dict(usage)
        for choice in payload.get("choices") or []:
            if not isinstance(choice, Mapping):
                continue
            delta = choice.get("delta")
            delta = delta if isinstance(delta, Mapping) else {}
            reasoning = delta.get("reasoning_content")
            if isinstance(reasoning, str) and reasoning:
                out.extend(self._feed_reasoning(reasoning))
            text = delta.get("content")
            if isinstance(text, str) and text:
                out.extend(self._feed_text(text))
            for call in delta.get("tool_calls") or []:
                if isinstance(call, Mapping):
                    out.extend(self._feed_tool(call))
            reason = choice.get("finish_reason")
            if reason:
                self.finish_reason = str(reason)
        return out

    def finish(self) -> list[str]:
        if self.failed:
            # error 事件已经是流的终点，不再补 response.completed
            return []
        out: list[str] = []
        output: list[dict[str, Any]] = []
        for kind, key in self.output:
            if kind == "reasoning":
                item = {
                    "id": self.reasoning_item_id,
                    "type": "reasoning",
                    "summary": [
                        {"type": "summary_text", "text": self.reasoning}
                    ],
                }
                out.append(
                    self._event(
                        "response.reasoning_summary_text.done",
                        {
                            "item_id": self.reasoning_item_id,
                            "output_index": self.reasoning_index,
                            "summary_index": 0,
                            "text": self.reasoning,
                        },
                    )
                )
                out.append(
                    self._event(
                        "response.reasoning_summary_part.done",
                        {
                            "item_id": self.reasoning_item_id,
                            "output_index": self.reasoning_index,
                            "summary_index": 0,
                            "part": {"type": "summary_text", "text": self.reasoning},
                        },
                    )
                )
                out.append(
                    self._event(
                        "response.output_item.done",
                        {"output_index": self.reasoning_index, "item": item},
                    )
                )
                output.append(item)
                continue
            if kind == "text":
                item = {
                    "id": self.text_item_id,
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": self.text, "annotations": []}
                    ],
                }
                out.append(
                    self._event(
                        "response.output_text.done",
                        {
                            "item_id": self.text_item_id,
                            "output_index": self.text_index,
                            "content_index": 0,
                            "text": self.text,
                        },
                    )
                )
                out.append(
                    self._event(
                        "response.content_part.done",
                        {
                            "item_id": self.text_item_id,
                            "output_index": self.text_index,
                            "content_index": 0,
                            "part": item["content"][0],
                        },
                    )
                )
                out.append(
                    self._event(
                        "response.output_item.done",
                        {"output_index": self.text_index, "item": item},
                    )
                )
                output.append(item)
                continue
            item = self.tools[key]
            if item.get("custom"):
                text = item.get("input") or ""
                if not text and item["arguments"]:
                    text = _custom_input(item["arguments"])
                item["input"] = text
                out.append(
                    self._event(
                        "response.custom_tool_call_input.done",
                        {
                            "item_id": item["id"],
                            "output_index": item["index"],
                            "input": text,
                        },
                    )
                )
                done: dict[str, Any] = {
                    "id": item["id"],
                    "type": "custom_tool_call",
                    "status": "completed",
                    "call_id": item["call_id"],
                    "name": item["name"],
                    "input": text,
                }
            else:
                done = {
                    "id": item["id"],
                    "type": "function_call",
                    "status": "completed",
                    "call_id": item["call_id"],
                    "name": item["name"],
                    "arguments": item["arguments"] or "{}",
                }
                out.append(
                    self._event(
                        "response.function_call_arguments.done",
                        {
                            "item_id": item["id"],
                            "output_index": item["index"],
                            "arguments": done["arguments"],
                        },
                    )
                )
            out.append(
                self._event(
                    "response.output_item.done",
                    {"output_index": item["index"], "item": done},
                )
            )
            output.append(done)
        reason = self.finish_reason
        if self.truncated and reason in {"", "stop"}:
            reason = "length"
        status, incomplete = _status(reason)
        final = self._response(status, output, incomplete)
        self.final_response = final
        out.append(self._event("response.completed", {"response": final}))
        return out

    def assistant_message(self) -> Optional[dict[str, Any]]:
        calls = [
            {
                "id": item["call_id"],
                "type": "function",
                "function": {
                    "name": item["name"],
                    "arguments": item["arguments"] or "{}",
                },
            }
            for kind, key in self.output
            if kind == "tool"
            for item in [self.tools.get(key)]
            if item and item.get("name")
        ]
        text = self.text or None
        if not text and not calls:
            return None
        message: dict[str, Any] = {"role": "assistant", "content": text}
        if calls:
            message["tool_calls"] = calls
        return message


# ---------------------------------------------------------------------------
# 流式适配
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


def _forward_headers(response: Response) -> dict[str, str]:
    """保留上游的排障头（账号、会话、请求 ID），只去掉响应体相关字段。"""

    skip = {"content-length", "content-type", "transfer-encoding", "connection"}
    return {
        key: value
        for key, value in response.headers.items()
        if key.lower() not in skip
    }


async def _stream_events(
    response: StreamingResponse,
    model: str,
    *,
    delta_messages: list[dict[str, Any]],
    store: bool,
    previous_response_id: str,
    custom_tools: Optional[set[str]] = None,
    parallel_tool_calls: bool = True,
    max_output_tokens: int = 0,
    api_key_id: str = "",
) -> AsyncIterator[str]:
    encoder = ResponsesStreamEncoder(
        model,
        previous_response_id=previous_response_id,
        custom_tools=custom_tools,
        parallel_tool_calls=parallel_tool_calls,
        max_output_tokens=max_output_tokens,
    )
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
        # 客户端断连时关闭上游流，避免连接与账号 inflight 槽位泄漏
        closer = getattr(iterator, "aclose", None)
        if closer is not None:
            try:
                await closer()
            except RuntimeError:
                pass
    for event in encoder.finish():
        yield event
    # 失败的一轮不落历史：残缺回复当上下文会让下一轮更糟
    if store and not encoder.failed:
        message = encoder.assistant_message()
        if message:
            HISTORY.put(
                encoder.response_id,
                previous=previous_response_id,
                messages=delta_messages,
                assistant=message,
                response=encoder.final_response,
                api_key_id=api_key_id,
            )


async def adapt_response(
    response: Response,
    model: str,
    *,
    delta_messages: list[dict[str, Any]],
    store: bool,
    previous_response_id: str = "",
    custom_tools: Optional[set[str]] = None,
    parallel_tool_calls: bool = True,
    max_output_tokens: int = 0,
    api_key_id: str = "",
) -> Response:
    """把 /v1/chat/completions 的响应改写成 Responses 格式。"""

    headers = _forward_headers(response)
    if isinstance(response, StreamingResponse):
        headers.update({"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        return StreamingResponse(
            _stream_events(
                response,
                model,
                delta_messages=delta_messages,
                store=store,
                previous_response_id=previous_response_id,
                custom_tools=custom_tools,
                parallel_tool_calls=parallel_tool_calls,
                max_output_tokens=max_output_tokens,
                api_key_id=api_key_id,
            ),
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
            status_code=502,
            content=error_payload(502, str(message or "upstream error")),
        )
    result = encode_result(
        payload if isinstance(payload, Mapping) else {},
        model,
        previous_response_id=previous_response_id,
        custom_tools=custom_tools,
        parallel_tool_calls=parallel_tool_calls,
        max_output_tokens=max_output_tokens,
    )
    if store:
        message = assistant_message_from_result(
            payload if isinstance(payload, Mapping) else {}
        )
        if message:
            HISTORY.put(
                result["id"],
                previous=previous_response_id,
                messages=delta_messages,
                assistant=message,
                response=result,
                api_key_id=api_key_id,
            )
    return JSONResponse(content=result, headers=headers)
