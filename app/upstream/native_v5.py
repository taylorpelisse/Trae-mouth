"""Trae 原生 agent V5 通道（/api/agent/v5）。

V5 与 V3 共用 masticate 加密与请求头，但把「任务 + commit」换成了
``generate`` 流：模型调用工具时先下发增量 ``tool_call_delta``，客户端
用 ``invoke`` 执行云端工具（ToolSearch），再用带 ``history_id_list``
的 ``generate`` 回灌结果。MCP 工具在 V5 里默认是 deferred 的，需要经过
``ToolSearch -> DeferExecuteTool`` 两步；这里把这两步收在网关内部，
下游只看到客户端声明的真实工具调用。
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Mapping, Optional

import httpx

from . import native_agent
from .ide_chat import UpstreamError

logger = logging.getLogger(__name__)

GENERATE_PATH = "/api/agent/v5/generate"
INVOKE_PATH = "/api/agent/v5/invoke"
COMPACT_PATH = "/api/agent/v5/compact"
STOP_PATH = "/api/agent/v5/stop"
DEFER_TOOL = "DeferExecuteTool"
SEARCH_TOOL = "ToolSearch"
MCP_SERVER = native_agent.MCP_SERVER
MCP_TOOL_PREFIX = native_agent.MCP_TOOL_PREFIX
# V5 1214__max 的 prompt_max_tokens=936000；输入估算器对 CJK 偏保守约
# 2%~4%，实测 1,679,976 中文字符估算 916,339 token、服务端实际 895,123。
# 925k 估算上限对应实测约 900k token，保留 ~30k 安全余量；超过则回退 V3。
# 超过约 0.5*max_context（~532k token）时服务端会触发压缩/4026；估算达到
# 480k 就先带 after_compaction=true，并在工具续接/后续轮次持续携带。
MAX_PROMPT_TOKENS = 925_000
COMPACTION_NUDGE_TOKENS = 480_000
# 开了跳过压缩时，如果上游仍在回灌工具结果的那一轮要求压缩，这份结果已被上游
# 收下、不能重发；这时改为带标记请求继续生成，用这句话作为本轮输入。
_SKIP_COMPACTION_PROMPT = (
    "工具结果已经收到，请根据结果继续完成任务，不要重复调用刚才的工具。"
)


def skip_compaction(config: Any) -> bool:
    """是否让每个 V5 请求都带 after_compaction=true，让上游跳过自动压缩。"""

    return bool(getattr(config, "native_v5_skip_compaction", True))

# V5 重放长历史时，prompt 里会有历史 [assistant tool calls]\nBash(...) 记录；
# 模型会照着这些记录直接按工具名调用。服务端只接受 ToolSearch 和
# DeferExecuteTool，对直接调用只生成一条「Tool's name X is not available in
# given tool list」的结果，不下发 tool_call_delta，并以 finish_reason=tool_calls
# 结束这一轮，网关看到的就是只出思考、没有调用。
# 规则写成正面步骤并附示例。早先的写法只强调「不要用 Bash、Read、Write、Edit
# 这样的裸名字」，把这些名字原样放在提示词末尾，实测反而让模型按这些名字直接
# 调用：同一份真实对话上旧规则 5 次全部失败，这一版 6 次都正确调用了工具。
_RULE_HEADING = "\n\n[Tool use in this session]\n"
_RULE_BODY = (
    "The tools of this session are loaded on demand: to use any tool you must call "
    "ToolSearch first and then DeferExecuteTool, in exactly this form:\n"
    '1. ToolSearch({"tool_names":["mcp_local_<ToolName>"]})\n'
    '2. DeferExecuteTool({"toolName":"mcp_local_<ToolName>","params":{<arguments of the tool>}})\n'
    "Example: to use the Read tool, call "
    'ToolSearch({"tool_names":["mcp_local_Read"]}) and then '
    'DeferExecuteTool({"toolName":"mcp_local_Read","params":{"file_path":"src/app.py"}}).\n'
    "Never write a tool call as plain text, and never end your turn with only a "
    "description of what you intend to do. If the task needs a tool, finish this "
    "turn with the DeferExecuteTool call."
)
# 整段重放：提示词本身就是到目前为止的对话。这个开头句的版本经过真实对话验证。
TOOL_PROTOCOL_RULE = (
    _RULE_HEADING
    + "The text above is the conversation so far. Continue it as the assistant. "
    + _RULE_BODY
)
# 续接新用户消息：提示词里只有这一条新消息，历史在服务端，不能说「上面是对话」。
RESUME_TOOL_RULE = (
    _RULE_HEADING
    + "This is an ongoing conversation; continue it as the assistant. "
    + _RULE_BODY
)

# 上一轮的直接调用被服务端拒绝后，重建时在规则后面追加的提醒。
REJECTED_CALL_MARK = "[Tool calls rejected]"


def retry_rule(rejected_tools: Any) -> str:
    """直接调用被服务端拒绝后，重建那一轮追加的提醒；没有拒绝记录时返回空串。"""

    names = sorted({str(name) for name in rejected_tools or [] if name})
    if not names:
        return ""
    return (
        "\n\n"
        + REJECTED_CALL_MARK
        + "\nYour previous turn called these tools directly by name and every call "
        "was rejected, so nothing was executed: "
        + ", ".join(names)
        + ". In this session a tool can only be used through two tool calls: first "
        'ToolSearch with {"tool_names":["mcp_local_<ToolName>"]}, then '
        'DeferExecuteTool with {"toolName":"mcp_local_<ToolName>","params":{<arguments>}}. '
        "Issue those two tool calls now; do not call a tool by its bare name."
    )


def prompt_with_tool_rules(
    prompt: str, entries: list[dict[str, Any]], rule: str = TOOL_PROTOCOL_RULE
) -> str:
    """给带工具的 V5 提示词追加工具调用规则（幂等）；没有工具时原样返回。"""

    if not entries or rule.strip() in prompt:
        return prompt
    return prompt + rule

# V5 模型工具名；与 V3 不同，V5 的 mcp 工具名是 mcp_<server>_<safe>，
# 默认 server 为 local。
_USAGE_KEYS = (
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "reasoning_tokens",
)
# 一轮 V5 请求里可能有多个 generate：模型先调 ToolSearch，再调
# DeferExecuteTool，每个 generate 都带着完整上下文。给客户端的用量里输入类
# 取单轮最大值，累加会把同一份上下文算两遍，客户端显示的上下文用量翻倍；
# 输出类是各轮新产生的内容，仍然累加。
_INPUT_USAGE_KEYS = (
    "prompt_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)
_OUTPUT_USAGE_KEYS = ("completion_tokens", "reasoning_tokens")


def build_run_context(
    resolved: Mapping[str, Any],
    entries: list[dict[str, Any]],
    *,
    agent_extra: Optional[Mapping[str, Any]] = None,
    capabilities_extra: Optional[Mapping[str, Any]] = None,
    run_context_extra: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """构造 V5 新上下文所需的 run_context。

    ``mode_type=2`` 对应目录里的 max 变体（例如 1214 的 __max，936k 输入）。
    ``available_tool_list`` 必须显式带上 DeferExecuteTool，否则服务端只
    暴露 ToolSearch，模型搜到工具后没有执行入口。
    """

    config_name = str(resolved.get("config_name") or "")
    tools = list(entries)
    agent: dict[str, Any] = {
        "agent_type": "solo_agent",
        "model_name": config_name,
        "config_name": config_name,
        "mode_type": 2,
    }
    if agent_extra:
        agent.update(agent_extra)
    capabilities: dict[str, Any] = {
        "available_tool_list": [DEFER_TOOL, SEARCH_TOOL],
        "mcp_tool_names": (
            {MCP_SERVER: [str(item.get("name") or "") for item in tools]}
            if tools
            else {}
        ),
        "mcp_tools": (
            [
                {
                    "server_name": MCP_SERVER,
                    "description": "trae-mouth client tools",
                    "tools": tools,
                }
            ]
            if tools
            else []
        ),
        # P2 官方能力默认空/关闭；调用方可按需传入。
        "sub_session_agents": [],
        "sub_session_agent_groups": {},
        "skills": [],
        "available_plugins": [],
        "connectors": [],
        "authorization_service_mode": "",
        "supports_server_skills": False,
        "mcp_folder_base_path": "",
    }
    if capabilities_extra:
        extra_caps = dict(capabilities_extra)
        available = extra_caps.pop("available_tool_list", None)
        if isinstance(available, list):
            capabilities["available_tool_list"] = list(
                dict.fromkeys(
                    [DEFER_TOOL, SEARCH_TOOL]
                    + [str(item) for item in available if item]
                )
            )
        capabilities.update(extra_caps)
    context: dict[str, Any] = {
        "agent": agent,
        "capabilities": capabilities,
    }
    if run_context_extra:
        context.update(run_context_extra)
    return context


def _turn_payload(turn: native_agent.NativeTurn) -> dict[str, str]:
    return {
        "user_message_id": turn.user_message_id,
        "conversation_id": turn.conversation_id,
        "agent_run_id": turn.agent_run_id,
    }


def build_new_body(
    resolved: Mapping[str, Any],
    entries: list[dict[str, Any]],
    *,
    prompt: str,
    turn: native_agent.NativeTurn,
    effort: str = "",
    image_ids: Optional[list[str]] = None,
    agent_extra: Optional[Mapping[str, Any]] = None,
    capabilities_extra: Optional[Mapping[str, Any]] = None,
    run_context_extra: Optional[Mapping[str, Any]] = None,
    user_message_extra: Optional[Mapping[str, Any]] = None,
    input_extra: Optional[Mapping[str, Any]] = None,
    body_extra: Optional[Mapping[str, Any]] = None,
    history_id_list: Optional[list[str]] = None,
    histories: Optional[list[dict[str, Any]]] = None,
    after_compaction: bool = False,
) -> dict[str, Any]:
    prompt = prompt_with_tool_rules(prompt, entries)
    messages: list[dict[str, Any]] = [
        {"type": "text", "text_content": prompt}
    ]
    for image_id in image_ids or []:
        if image_id:
            messages.append({"type": "image", "image_id": image_id})
    user_message: dict[str, Any] = {"messages": messages}
    if user_message_extra:
        user_message.update(user_message_extra)
    input_obj: dict[str, Any] = {"user_message": user_message}
    if input_extra:
        input_obj.update(input_extra)
    body: dict[str, Any] = {
        "history_id_list": list(history_id_list or []),
        "input": input_obj,
        "turn": _turn_payload(turn),
        "run_context": build_run_context(
            resolved,
            entries,
            agent_extra=agent_extra,
            capabilities_extra=capabilities_extra,
            run_context_extra=run_context_extra,
        ),
        "output_length_recovery_supported": True,
    }
    if after_compaction:
        body["after_compaction"] = True
    if histories:
        body["histories"] = list(histories)
    if effort:
        body["options"] = {"reasoning_effort_level": effort}
    if body_extra:
        body.update(body_extra)
    return body


def build_resume_body(
    turn: native_agent.NativeTurn,
    *,
    prompt: str,
    image_ids: Optional[list[str]] = None,
    effort: str = "",
    histories: Optional[list[dict[str, Any]]] = None,
    entries: Optional[list[dict[str, Any]]] = None,
    user_message_extra: Optional[Mapping[str, Any]] = None,
    input_extra: Optional[Mapping[str, Any]] = None,
    body_extra: Optional[Mapping[str, Any]] = None,
    after_compaction: Optional[bool] = None,
) -> dict[str, Any]:
    """已有 V5 上下文的新用户轮：只带本轮输入，历史由 history_id_list 给出。

    续接轮同样要带 V5 工具协议约束：初始轮里那段规则离新输入越来越远，
    模型在后续轮容易照历史记忆直接输出裸工具名，被服务端以 unknown_name
    拒绝。每轮末尾重申一次，和新建上下文保持一致。
    """

    prompt = prompt_with_tool_rules(
        prompt, list(entries or []), RESUME_TOOL_RULE
    )
    messages: list[dict[str, Any]] = [
        {"type": "text", "text_content": prompt}
    ]
    for image_id in image_ids or []:
        if image_id:
            messages.append({"type": "image", "image_id": image_id})
    user_message: dict[str, Any] = {"messages": messages}
    if user_message_extra:
        user_message.update(user_message_extra)
    input_obj: dict[str, Any] = {"user_message": user_message}
    if input_extra:
        input_obj.update(input_extra)
    body: dict[str, Any] = {
        "context_id": turn.context_id,
        "history_id_list": list(turn.history_ids),
        "input": input_obj,
        "turn": _turn_payload(turn),
        "output_length_recovery_supported": True,
    }
    # 不传时沿用会话自身的标记；调用方可以显式指定（例如开了跳过压缩时）
    flagged = turn.after_compaction if after_compaction is None else bool(after_compaction)
    if flagged:
        body["after_compaction"] = True
    if histories:
        body["histories"] = list(histories)
    if effort:
        body["options"] = {"reasoning_effort_level": effort}
    if body_extra:
        body.update(body_extra)
    return body


def build_continue_body(
    turn: native_agent.NativeTurn,
    results: list[dict[str, Any]],
    *,
    input_extra: Optional[Mapping[str, Any]] = None,
    body_extra: Optional[Mapping[str, Any]] = None,
    histories: Optional[list[dict[str, Any]]] = None,
    after_compaction: Optional[bool] = None,
) -> dict[str, Any]:
    input_obj: dict[str, Any] = {"tool_results": {"results": results}}
    if input_extra:
        input_obj.update(input_extra)
    body: dict[str, Any] = {
        "context_id": turn.context_id,
        "history_id_list": list(turn.history_ids),
        "input": input_obj,
        "turn": _turn_payload(turn),
        "output_length_recovery_supported": True,
    }
    # 不传时沿用会话自身的标记；调用方可以显式指定（例如开了跳过压缩时）
    flagged = turn.after_compaction if after_compaction is None else bool(after_compaction)
    if flagged:
        body["after_compaction"] = True
    if histories:
        body["histories"] = list(histories)
    if body_extra:
        body.update(body_extra)
    return body


def build_inbox_sub_session_result(
    sub_session_agent_run_id: str,
    parent_tool_call_id: str,
    *,
    output: Any = None,
    error: str = "",
    status: str = "completed",
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "sub_session_agent_run_id": sub_session_agent_run_id,
        "parent_tool_call_id": parent_tool_call_id,
        "status": status,
    }
    if output is not None:
        item["output"] = output
    if error:
        item["error"] = error
    return {"sub_session_result": item}


def build_inbox_agent_message(
    message_id: str,
    source_conversation_id: str,
    *,
    source_agent_run_id: str = "",
    source_tool_call_id: str = "",
    source_tool_name: str = "",
    content: Any = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "message_id": message_id,
        "source_conversation_id": source_conversation_id,
        "source_agent_run_id": source_agent_run_id,
        "source_tool_call_id": source_tool_call_id,
        "source_tool_name": source_tool_name,
    }
    if content is not None:
        item["content"] = content
    return {"agent_message": item}


def build_inbox_async_tool_result(
    tool_call_id: str,
    tool_name: str,
    *,
    status: str = "success",
    content: Any = None,
    error_message: str = "",
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "tool_call_id": tool_call_id,
        "tool_name": tool_name,
        "status": status,
    }
    if content is not None:
        item["content"] = content
    if error_message:
        item["error_message"] = error_message
    return {"async_tool_result": item}


def build_inbox(
    items: list[dict[str, Any]],
    *,
    materials: Optional[Any] = None,
) -> dict[str, Any]:
    return {
        "items": list(items),
        "materials": [] if materials is None else materials,
    }


def build_scheduled_task_input(task_id: str, task_name: str = "") -> dict[str, Any]:
    return {"task_id": task_id, "task_name": task_name}


def build_product_inbox_input(
    entries: list[dict[str, Any]],
    *,
    materialized_input: Any = True,
) -> dict[str, Any]:
    return {
        "materialized_input": materialized_input,
        "entries": list(entries),
    }


def build_fork_body(
    resolved: Mapping[str, Any],
    entries: list[dict[str, Any]],
    *,
    prompt: str,
    turn: native_agent.NativeTurn,
    history_id_list: list[str],
    histories: list[dict[str, Any]],
    effort: str = "",
    claude_fork_source: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """从已有历史分叉出新 V5 上下文（类似官方 fork/resume）。"""

    run_context_extra = (
        {"claude_fork_source": dict(claude_fork_source)}
        if claude_fork_source
        else None
    )
    return build_new_body(
        resolved,
        entries,
        prompt=prompt,
        turn=turn,
        effort=effort,
        history_id_list=history_id_list,
        histories=histories,
        run_context_extra=run_context_extra,
        after_compaction=turn.after_compaction,
    )


def build_render_state(
    *,
    current_mode: str = "",
    plan_mode_activated: bool = False,
    notify_user_status: str = "",
) -> dict[str, Any]:
    state: dict[str, Any] = {}
    if current_mode:
        state["current_mode"] = current_mode
    if plan_mode_activated:
        state["plan_mode_activated"] = True
    if notify_user_status:
        state["notify_user_status"] = notify_user_status
    return state


def tool_result_entry(
    call_id: str,
    tool_name: str,
    content: Any,
    *,
    is_error: bool = False,
) -> dict[str, Any]:
    text = content if isinstance(content, str) else native_agent._text_of(content)
    entry: dict[str, Any] = {
        "tool_call_id": call_id,
        "tool_name": tool_name,
        "status": "error" if is_error else "success",
        "content": text,
        "is_truncated": False,
    }
    if is_error:
        entry["error_message"] = text[:500]
    return entry


async def invoke_v5(
    config: Any,
    token: str,
    user_id: str,
    device: Any,
    body: Mapping[str, Any],
    *,
    transport: Any = None,
    client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    """调用 V5 invoke（目前用于 ToolSearch 等云端工具）。"""

    timeout = httpx.Timeout(connect=30.0, read=180.0, write=30.0, pool=30.0)
    owned = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=timeout, transport=transport)
    urls = native_agent._urls(config, INVOKE_PATH)
    last_error = ""
    try:
        for attempt in range(2):
            at, at_ms = native_agent._request_clock()
            pin_bytes = os.urandom(8)
            pin = pin_bytes.hex()
            plain = json.dumps(
                body, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            encrypted = native_agent.encrypt_body(plain, pin=pin_bytes, at=at)
            headers = native_agent._headers(
                config, token, user_id, device, pin, at, at_ms=at_ms
            )
            headers["Content-Type"] = "application/json"
            headers["Accept"] = "application/json, text/event-stream"
            headers["x-trae-request-id"] = "req_" + uuid.uuid4().hex
            for url in urls:
                try:
                    response = await client.post(
                        url, headers=headers, content=encrypted
                    )
                except (httpx.HTTPError, OSError) as exc:
                    last_error = f"native v5 invoke failed: {exc}"
                    continue
                status = response.status_code
                detail = response.text[:400]
                if status < 400:
                    try:
                        data = response.json()
                    except ValueError as exc:
                        raise native_agent.NativeUnavailable(
                            f"native v5 invoke invalid JSON: {detail}",
                            deterministic=True,
                        ) from exc
                    if not isinstance(data, Mapping):
                        raise native_agent.NativeUnavailable(
                            "native v5 invoke returned non-object",
                            deterministic=True,
                        )
                    if data.get("code") == 0 and isinstance(
                        data.get("tool_result"), Mapping
                    ):
                        return dict(data)
                    action = str(data.get("recovery_action") or "")
                    message = (
                        data.get("message")
                        or data.get("error")
                        or json.dumps(data, ensure_ascii=False)[:300]
                    )
                    if action == "rebuild_context":
                        raise native_agent.NativeUnavailable(
                            f"native v5 invoke rebuild_context: {message}"
                        )
                    if action in {"retry_request", "continue"}:
                        last_error = f"native v5 invoke {action}: {message}"
                        if action == "retry_request" and attempt == 0:
                            break
                        raise native_agent.NativeUnavailable(
                            f"native v5 invoke {action}: {message}"
                        )
                    raise native_agent.NativeUnavailable(
                        f"native v5 invoke rejected: {message}",
                        deterministic=True,
                    )
                if status in {401, 403, 429}:
                    raise UpstreamError(
                        f"native v5 invoke HTTP {status}: {detail}",
                        status_code=status,
                    )
                if status == 400:
                    raise native_agent.NativeUnavailable(
                        f"native v5 invoke HTTP 400: {detail}",
                        deterministic=True,
                    )
                if status in {404, 405, 410, 501}:
                    last_error = f"native v5 invoke HTTP {status}: {detail}"
                    continue
                if status == 409:
                    raise native_agent.NativeUnavailable(
                        f"native v5 context unavailable: {detail}"
                    )
                if status >= 500:
                    last_error = f"native v5 invoke HTTP {status}: {detail}"
                    break
                raise native_agent.NativeUnavailable(
                    f"native v5 invoke HTTP {status}: {detail}",
                    deterministic=True,
                )
            if attempt == 0:
                await asyncio.sleep(0.5)
        raise native_agent.NativeUnavailable(last_error or "native v5 invoke failed")
    finally:
        if owned:
            await client.aclose()


async def compact_v5(
    config: Any,
    token: str,
    user_id: str,
    device: Any,
    body: Mapping[str, Any],
    *,
    transport: Any = None,
    client: Optional[httpx.AsyncClient] = None,
) -> list[dict[str, Any]]:
    """调用 V5 compact 并返回 compaction.updates；内部消费压缩 SSE。"""

    updates: list[dict[str, Any]] = []
    completed = False
    stream = native_agent.stream_native(
        config,
        token,
        user_id,
        device,
        body,
        COMPACT_PATH,
        transport=transport,
        client=client,
        retries=0,
    )
    try:
        async for event in stream:
            name = str(event.get("event") or "")
            data = event.get("data")
            if not isinstance(data, Mapping):
                continue
            if name == "error":
                _raise_v5_error(data)
            if name == "compaction":
                raw_updates = data.get("updates")
                if isinstance(raw_updates, list):
                    for item in raw_updates:
                        if isinstance(item, Mapping):
                            updates.append(dict(item))
                continue
            if name == "compact_finish":
                continue
            if name == "request_completion":
                status = str(data.get("status") or "")
                if status and status not in {"completed", "success"}:
                    raise UpstreamError(
                        f"native v5 compact {status}",
                        status_code=502,
                        account_fault=False,
                    )
                completed = True
                continue
    finally:
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:
                pass
    if not completed:
        raise native_agent.NativeUnavailable(
            "native v5 compact ended before completion"
        )
    return updates


async def stop_v5(
    config: Any,
    token: str,
    user_id: str,
    device: Any,
    context_id: str,
    action: str = "cancel",
    *,
    transport: Any = None,
    client: Optional[httpx.AsyncClient] = None,
) -> bool:
    """调用 V5 stop；用于客户端断开时取消上下文。"""

    if not context_id or action not in {"cancel", "finish"}:
        return False
    owned = client is None
    if client is None:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=15.0, write=10.0, pool=10.0),
            transport=transport,
        )
    urls = native_agent._urls(config, STOP_PATH)
    try:
        at, at_ms = native_agent._request_clock()
        pin_bytes = os.urandom(8)
        pin = pin_bytes.hex()
        plain = json.dumps(
            {"context_id": context_id, "action": action},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        encrypted = native_agent.encrypt_body(plain, pin=pin_bytes, at=at)
        headers = native_agent._headers(
            config, token, user_id, device, pin, at, at_ms=at_ms
        )
        headers["Content-Type"] = "application/json"
        headers["Accept"] = "application/json"
        headers["x-trae-request-id"] = "req_" + uuid.uuid4().hex
        for url in urls:
            try:
                response = await client.post(
                    url,
                    headers=headers,
                    content=encrypted,
                    timeout=10.0,
                )
            except (httpx.HTTPError, OSError):
                continue
            if response.status_code >= 400:
                logger.debug(
                    "native v5 stop HTTP %s: %s",
                    response.status_code,
                    response.text[:200],
                )
                continue
            try:
                data = response.json()
            except ValueError:
                continue
            if isinstance(data, Mapping) and data.get("code") in (0, "0", None):
                logger.info(
                    "native v5 stop accepted: context=%s action=%s",
                    context_id,
                    action,
                )
                return True
        return False
    finally:
        if owned:
            await client.aclose()


def _merge_json(acc: Any, delta: Any) -> Any:
    if isinstance(acc, dict) and isinstance(delta, Mapping):
        for key, value in delta.items():
            if key in acc:
                acc[key] = _merge_json(acc[key], value)
            else:
                acc[key] = copy.deepcopy(value)
        return acc
    if isinstance(acc, list) and isinstance(delta, list):
        for index, value in enumerate(delta):
            if index < len(acc):
                acc[index] = _merge_json(acc[index], value)
            else:
                acc.append(copy.deepcopy(value))
        return acc
    if isinstance(acc, str) and isinstance(delta, str):
        return acc + delta
    return copy.deepcopy(delta)


def _add_usage(total: dict[str, int], data: Mapping[str, Any]) -> None:
    for key in _USAGE_KEYS:
        value = data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            total[key] = total.get(key, 0) + int(value)


def _merge_round_usage(
    total: dict[str, int], context: dict[str, int], data: Mapping[str, Any]
) -> None:
    """把一轮 generate 的 token_usage 并入请求用量。

    ``total`` 是各轮累加值，记账按它分摊；``context`` 是给客户端看的上下文
    大小，输入类取单轮最大值，输出类累加。
    """

    _add_usage(total, data)
    for key in _INPUT_USAGE_KEYS + _OUTPUT_USAGE_KEYS:
        value = data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if key in _INPUT_USAGE_KEYS:
                context[key] = max(context.get(key, 0), int(value))
            else:
                context[key] = context.get(key, 0) + int(value)


def _reported_usage(
    total: Mapping[str, int], context: Mapping[str, int]
) -> dict[str, int]:
    usage = dict(context)
    if "prompt_tokens" in usage or "completion_tokens" in usage:
        usage["total_tokens"] = (
            usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)
        )
    elif "total_tokens" in total:
        usage["total_tokens"] = total["total_tokens"]
    return usage


def _escape_fragment(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)[1:-1]


class IncrementalParamsWriter:
    """把 V5 的结构化 params 增量拼成合法的 JSON 字符串增量。

    V5 的 ``arguments_delta`` 不是原始字符串片段，而是按 JSON 路径组织的
    增量树：字符串叶子做拼接、对象按 key 合并、数组按 index 合并。这里
    按模型生成 JSON 的键顺序边收边发，让下游 OpenAI 客户端能增量显示
    工具参数；末尾在 tool_call_done 时补齐闭合括号。
    """

    def __init__(self) -> None:
        self.root: dict[str, Any] = {
            "kind": "obj",
            "children": {},
            "order": [],
            "emitted": 0,
        }
        self.stack: list[dict[str, Any]] = []
        self.pending: list[str] = []
        self._text = ""
        self._unread: list[str] = []
        self.broken = False
        self._opened = False

    @property
    def text(self) -> str:
        """已发出的完整参数文本。只在收尾时读取，所以到读取时再合并。"""
        if self._unread:
            self._text += "".join(self._unread)
            self._unread.clear()
        return self._text

    def _emit(self, value: str) -> None:
        if value:
            self.pending.append(value)

    def _take(self) -> list[str]:
        if not self.pending:
            return []
        out = self.pending
        self.pending = []
        self._unread.extend(out)
        return out

    def _close_to(self, depth: int) -> None:
        while len(self.stack) > depth:
            node = self.stack.pop()
            kind = node["kind"]
            if kind == "obj":
                self._emit("}")
            elif kind == "arr":
                self._emit("]")
            elif kind == "str":
                # 未写出左引号的占位串（空串占位且没有后续字符串）要补一对引号
                self._emit('"' if node.get("opened") else '""')

    def _open_root(self) -> None:
        if not self._opened:
            self._opened = True
            self._emit("{")
            self.stack.append(self.root)

    def _apply_obj(self, node: dict[str, Any], delta: Mapping[str, Any]) -> None:
        # 先处理已有 key 的增量（可能包括正在打开的字符串追加），再开新 key。
        for key, value in delta.items():
            if key in node["children"]:
                self._apply_value(node["children"][key], value, key)
        for key, value in delta.items():
            if key in node["children"]:
                continue
            if node not in self.stack:
                self.broken = True
                logger.warning("v5 incremental writer: update closed object key=%s", key)
                continue
            depth = self.stack.index(node) + 1
            self._close_to(depth)
            if node["emitted"] > 0:
                self._emit(",")
            self._emit(json.dumps(str(key), ensure_ascii=False))
            self._emit(":")
            node["emitted"] += 1
            node["order"].append(key)
            child = self._new_node(value)
            node["children"][key] = child
            self._apply_new(child, value)

    def _apply_arr(self, node: dict[str, Any], delta: list[Any]) -> None:
        children = node["children"]
        for index, value in enumerate(delta):
            if index < len(children):
                self._apply_value(children[index], value, str(index))
        for index, value in enumerate(delta):
            if index < len(children):
                continue
            if node not in self.stack:
                self.broken = True
                logger.warning(
                    "v5 incremental writer: update closed array index=%s", index
                )
                continue
            if index != len(children):
                # 数组下标跳跃在模型输出里几乎不会出现；保持顺序输出。
                self.broken = True
                logger.warning(
                    "v5 incremental writer: array index gap %s -> %s",
                    len(children),
                    index,
                )
                continue
            depth = self.stack.index(node) + 1
            self._close_to(depth)
            if node["emitted"] > 0:
                self._emit(",")
            node["emitted"] += 1
            child = self._new_node(value)
            children.append(child)
            self._apply_new(child, value)

    def _new_node(self, value: Any) -> dict[str, Any]:
        if isinstance(value, Mapping):
            return {"kind": "obj", "children": {}, "order": [], "emitted": 0}
        if isinstance(value, list):
            return {"kind": "arr", "children": [], "emitted": 0}
        if isinstance(value, str):
            return {"kind": "str", "value": "", "opened": False}
        return {"kind": "scalar", "value": value, "emitted": False}

    def _apply_new(self, node: dict[str, Any], value: Any) -> None:
        kind = node["kind"]
        if kind == "obj":
            self._emit("{")
            self.stack.append(node)
            if isinstance(value, Mapping):
                self._apply_obj(node, value)
        elif kind == "arr":
            self._emit("[")
            self.stack.append(node)
            if isinstance(value, list):
                self._apply_arr(node, value)
        elif kind == "str":
            # 空串先不输出引号：上游常拿 "" 当数值/布尔字段的占位符，
            # 等随后真正的值到达时再按实际类型写；流式过程中提前写引号
            # 会让下游拼出 "score":"98 这种坏 JSON。
            self.stack.append(node)
            if isinstance(value, str) and value:
                node["opened"] = True
                node["value"] = value
                self._emit('"')
                self._emit(_escape_fragment(value))
        else:
            node["emitted"] = True
            self._emit(
                json.dumps(node["value"], ensure_ascii=False, separators=(",", ":"))
            )

    def _convert_placeholder(self, node: dict[str, Any], value: Any) -> None:
        """空串占位节点收到非字符串值时，原位改成真实的标量。"""

        if node not in self.stack:
            self.broken = True
            logger.warning("v5 incremental writer: late scalar update")
            return
        if self.stack[-1] is not node:
            self.broken = True
            logger.warning("v5 incremental writer: scalar update not at top")
            return
        self.stack.pop()
        node["kind"] = "scalar"
        node["value"] = value
        node["emitted"] = True
        node.pop("opened", None)
        self._emit(json.dumps(value, ensure_ascii=False, separators=(",", ":")))

    def _apply_value(self, node: dict[str, Any], value: Any, path: str) -> None:
        kind = node["kind"]
        if kind == "obj":
            if isinstance(value, Mapping):
                self._apply_obj(node, value)
            return
        if kind == "arr":
            if isinstance(value, list):
                self._apply_arr(node, value)
            return
        if kind == "str":
            if not isinstance(value, str):
                if not node.get("opened"):
                    self._convert_placeholder(node, value)
                    return
                # 字符串已经开始下发，后面再来数值无法改写已发出的字节
                self.broken = True
                logger.warning(
                    "v5 incremental writer: non-string update after string path=%s",
                    path,
                )
                return
            if not value:
                return
            if node not in self.stack:
                self.broken = True
                logger.warning(
                    "v5 incremental writer: late append to closed string path=%s",
                    path,
                )
                return
            if self.stack[-1] is not node:
                self.broken = True
                logger.warning(
                    "v5 incremental writer: append to non-top string path=%s",
                    path,
                )
                return
            if not node.get("opened"):
                node["opened"] = True
                self._emit('"')
            node["value"] += value
            self._emit(_escape_fragment(value))
            return
        # scalar：模型不会在写出后改标量；重复相同值忽略。
        if node["value"] != value:
            logger.debug(
                "v5 incremental writer: scalar changed path=%s %r -> %r",
                path,
                node["value"],
                value,
            )
            node["value"] = value

    def apply(self, params: Any) -> list[str]:
        if params is None:
            return []
        if not isinstance(params, Mapping):
            self.broken = True
            logger.warning("v5 incremental writer: non-object params")
            return []
        self._open_root()
        self._apply_obj(self.root, params)
        return self._take()

    def finish(self) -> list[str]:
        self._open_root()
        self._close_to(0)
        return self._take()


def _map_client_tool(
    native_name: Any, back_map: Mapping[str, str]
) -> tuple[str, bool]:
    name = str(native_name or "")
    if not name:
        return "", False
    if name in back_map:
        return back_map[name], True
    if name.startswith(MCP_TOOL_PREFIX):
        inner = name[len(MCP_TOOL_PREFIX) :]
        mapped = back_map.get(MCP_TOOL_PREFIX + inner) or back_map.get(inner)
        if mapped:
            return mapped, True
        return inner, False
    if MCP_TOOL_PREFIX + name in back_map:
        return back_map[MCP_TOOL_PREFIX + name], True
    declared = set(back_map.values())
    if name in declared:
        return name, True
    return name, False


def _ambiguous_name(native_name: str, back_map: Mapping[str, str]) -> bool:
    """当前 toolName 是否还可能继续追加成另一个已声明工具。"""

    if not native_name:
        return True
    for key in back_map:
        if len(key) > len(native_name) and key.startswith(native_name):
            return True
    return False


@dataclass
class _V5Call:
    index: int
    id: str
    name: str = ""
    target: str = ""
    args_obj: dict[str, Any] = field(default_factory=dict)
    raw_deltas: list[dict[str, Any]] = field(default_factory=list)
    raw_text: str = ""
    writer: Optional[IncrementalParamsWriter] = None
    started: bool = False
    mapped_name: str = ""
    declared: bool = False
    finished: bool = False
    done: bool = False
    saw_params: bool = False


def _final_arguments(call: _V5Call) -> str:
    """发给下游的最终参数。

    增量写入器按片段到达顺序拼参数：上游把新参数和另一个参数的开头放进
    同一片段时，写入器会提前关闭那个字符串并丢掉后续内容。合并后的 params
    不受片段顺序影响；两者不一致时以它为准，一致时保持原来的输出不变。
    """

    text = call.writer.text if call.writer is not None else ""
    params = call.args_obj.get("params")
    if not isinstance(params, Mapping):
        return text or "{}"
    try:
        if json.loads(text) == params:
            return text
    except ValueError:
        pass
    return json.dumps(params, ensure_ascii=False, separators=(",", ":"))


def _streamed_string_params(call: _V5Call) -> dict[str, str]:
    """当前已合并参数里的顶层字符串字段快照，供翻译层增量下发。"""

    params = call.args_obj.get("params")
    if not isinstance(params, Mapping):
        return {}
    return {
        str(key): value
        for key, value in params.items()
        if isinstance(value, str)
    }


def _raise_v5_error(data: Mapping[str, Any]) -> None:
    code = str(data.get("code") or "")
    message = str(data.get("message") or data.get("error") or "").strip()
    if not message:
        message = f"native v5 error {code}".strip()
    logger.warning(
        "native v5 upstream error: code=%s message=%s", code, message[:300]
    )
    # 业务码要保留在错误文本里，账号状态才能显示异常（4026/4011 等）。
    message = native_agent.error_message_with_code(message, code)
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
    action = str(data.get("recovery_action") or "")
    if action == "rebuild_context":
        raise native_agent.NativeUnavailable(
            f"native v5 rebuild_context: {message}"
        )
    if action == "retry_request":
        # 积分不足（1008/4008）即使带 retry_request 也要按账号故障处理，
        # 否则不会归零余额、不会换号。
        exhausted = (
            code in {"4008", "1008"}
            or "exceeded the quota" in lowered
            or "积分不足" in lowered
            or "额度不足" in lowered
        )
        raise UpstreamError(
            f"native v5 retry_request: {message}",
            status_code=503,
            account_fault=exhausted,
            code=code,
        )
    if code in {"5100010", "5100013", "4026"} or "context" in lowered and (
        "unavailable" in lowered or "does not match" in lowered
    ):
        raise native_agent.NativeUnavailable(
            f"native v5 context error: {message}"
        )
    if request_side:
        raise native_agent.NativeUnavailable(
            f"native v5 request rejected: {message}", deterministic=True
        )
    if code in {"9090", "991210"}:
        raise UpstreamError(message, status_code=503, account_fault=False)
    raise UpstreamError(
        message,
        status_code=502,
        account_fault=native_agent.error_is_account_fault(code, message),
        code=code,
    )


def error_kind(exc: BaseException) -> str:
    """把 v5 失败归为可恢复类型：busy / rebuild / transient / 空串。

    - busy：上下文被上一轮占用（5200000），等待后重试同一请求即可；
    - rebuild：上下文过期/不可用（5100010 或 rebuild_context），需要重建 v5 上下文；
    - transient：上下文存储临时故障（5900002 / not confirmed / i/o timeout），短退避重试。
    """

    message = str(exc or "").strip()
    lowered = message.lower()
    if not message:
        return ""
    if "5200000" in message or "context is busy" in lowered:
        return "busy"
    if (
        "5100010" in message
        or "context is unavailable" in lowered
        or "rebuild_context" in lowered
    ):
        return "rebuild"
    if (
        "5900002" in message
        or "not confirmed" in lowered
        or "i/o timeout" in lowered
    ):
        return "transient"
    return ""


async def adapt_v5(
    config: Any,
    token: str,
    user_id: str,
    device: Any,
    turn: native_agent.NativeTurn,
    body: Mapping[str, Any],
    back_map: Mapping[str, str],
    *,
    transport: Any = None,
    client: Optional[httpx.AsyncClient] = None,
    retries: int = 0,
    auto_tool: Optional[
        Callable[[Mapping[str, Any], str], Optional[Mapping[str, Any]]]
    ] = None,
    internal_tools: Optional[set[str]] = None,
) -> AsyncIterator[dict[str, Any]]:
    """运行 V5 的一轮（含内部 ToolSearch 往返），产出翻译层事件。"""

    usage_total: dict[str, int] = {}
    # 给客户端的上下文大小：输入类取单轮最大值
    usage_context: dict[str, int] = {}
    rounds = 0
    compaction_rounds = 0
    history_retries = 0
    output_retries = 0
    current_body: Mapping[str, Any] | bytes = body
    emitted_any = False
    declared_names = set(back_map.values())
    # 本轮请求体已经包含上一轮暂存的代答结果，这里重新累计。
    turn.auto_results = []
    # 开了跳过压缩时请求体里的标记来自开关，不代表这段会话压缩过，不记到会话上
    skip = skip_compaction(config)
    if body.get("after_compaction") and not skip:
        turn.after_compaction = True
    initial_histories = body.get("histories")
    if isinstance(initial_histories, list):
        for item in initial_histories:
            if not isinstance(item, Mapping):
                continue
            history_id = str(item.get("history_id") or "")
            if not history_id:
                continue
            if history_id not in turn.history_ids:
                turn.history_ids.append(history_id)
            if not any(
                str(existing.get("history_id") or "") == history_id
                for existing in turn.histories
                if isinstance(existing, Mapping)
            ):
                turn.histories.append(dict(item))
    body = None  # 改写后的请求体此后只经 current_body 使用

    def editable_body() -> dict[str, Any]:
        """把当前请求体还原成可修改的字典，只在需要改写后重发的流程里调用。"""
        if isinstance(current_body, bytes):
            return json.loads(current_body)
        return dict(current_body)

    def emit(event: dict[str, Any]) -> dict[str, Any]:
        nonlocal emitted_any
        emitted_any = True
        return event

    def wrap_runtime_error(exc: BaseException) -> None:
        if isinstance(exc, native_agent.NativeUnavailable) and emitted_any:
            raise UpstreamError(
                f"native v5 mid-stream failure: {exc}",
                status_code=502,
                account_fault=False,
            ) from exc

    def turn_identity() -> dict[str, str]:
        return {
            "user_message_id": turn.user_message_id,
            "conversation_id": turn.conversation_id,
            "agent_run_id": turn.agent_run_id,
        }

    def fail_or_fallback(message: str) -> None:
        if emitted_any:
            raise UpstreamError(
                message, status_code=502, account_fault=False
            )
        raise native_agent.NativeUnavailable(message)

    def usage_event() -> Optional[dict[str, Any]]:
        """本轮的用量事件；上游没给用量时返回 None。

        账单分摊用各轮累加值，客户端和用量记录拿到的是单轮的上下文大小。
        """

        if not usage_total:
            return None
        turn.billed_prompt_tokens = usage_total.get("prompt_tokens", 0)
        turn.billed_cached_tokens = int(
            usage_total.get("cache_read_input_tokens", 0)
        ) + int(usage_total.get("cache_creation_input_tokens", 0))
        turn.billed_completion_tokens = int(usage_total.get("completion_tokens", 0))
        turn.reported_prompt_tokens = int(usage_context.get("prompt_tokens", 0) or 0)
        return {
            "event": "token_usage",
            "data": {"usage": _reported_usage(usage_total, usage_context)},
        }

    while True:
        calls: dict[str, _V5Call] = {}
        order: list[str] = []
        finish_reason = ""
        completed = False
        completion_status = ""
        completion_data: dict[str, Any] = {}
        missing_history_ids: list[str] = []
        # 模型直接按工具名调用、被服务端拒绝的工具名
        rejected_tools: list[str] = []
        output_failure: Optional[dict[str, Any]] = None
        output_error_data: Optional[dict[str, Any]] = None
        reasoning_seen = False
        if isinstance(current_body, Mapping):
            # 发出去的请求体只保留序列化后的字节：改写后的结构比字节大近一倍，
            # 而这个协程要活到整段流式输出结束。
            current_body = native_agent.wire_bytes(current_body)
        stream = native_agent.stream_native(
            config,
            token,
            user_id,
            device,
            current_body,
            GENERATE_PATH,
            transport=transport,
            client=client,
            retries=retries if rounds == 0 else 0,
        )
        try:
            async for event in stream:
                name = str(event.get("event") or "")
                data = event.get("data")
                if not isinstance(data, Mapping):
                    continue
                if name == "context_config":
                    context_id = str(data.get("context_id") or "")
                    if context_id:
                        turn.context_id = context_id
                    model = data.get("model")
                    if isinstance(model, Mapping):
                        logger.info(
                            "native v5 context: model=%s prompt_max=%s max_tokens=%s",
                            model.get("model_name"),
                            model.get("prompt_max_tokens"),
                            model.get("max_tokens"),
                        )
                    continue
                if name == "history":
                    replaces = data.get("replaces_history_ids")
                    if isinstance(replaces, list):
                        drop = {str(item) for item in replaces if item}
                        if drop:
                            turn.history_ids = [
                                item
                                for item in turn.history_ids
                                if str(item) not in drop
                            ]
                            turn.histories = [
                                item
                                for item in turn.histories
                                if str(item.get("history_id") or "")
                                not in drop
                            ]
                    history = data.get("history")
                    if isinstance(history, Mapping):
                        history_id = str(history.get("history_id") or "")
                        if history_id:
                            if history_id not in turn.history_ids:
                                turn.history_ids.append(history_id)
                            entry = dict(history)
                            for index, item in enumerate(turn.histories):
                                if (
                                    str(item.get("history_id") or "")
                                    == history_id
                                ):
                                    turn.histories[index] = entry
                                    break
                            else:
                                turn.histories.append(entry)
                        # 直接调用被拒绝时服务端不下发 tool_call_delta，只补一条
                        # 「Tool's name X is not available in given tool list」的
                        # 工具结果；记下被拒绝的名字，重建时据此提醒。
                        source = str(history.get("source") or "")
                        if (
                            source
                            and source not in rejected_tools
                            and "not available in given tool list"
                            in str(history.get("messages") or "")
                        ):
                            rejected_tools.append(source)
                    continue
                if name == "reasoning_delta":
                    delta = data.get("delta")
                    if not isinstance(delta, str) or not delta:
                        delta = data.get("reasoning_content") or data.get("text")
                    if isinstance(delta, str) and delta:
                        reasoning_seen = True
                        yield emit(
                            {"event": "reasoning_delta", "data": {"delta": delta}}
                        )
                    continue
                if name == "output_text_delta":
                    delta = data.get("delta")
                    phase = str(data.get("phase") or "").lower()
                    if phase in {
                        "thinking",
                        "reasoning",
                        "thought",
                        "analysis",
                    }:
                        if isinstance(delta, str) and delta:
                            reasoning_seen = True
                            yield emit(
                                {
                                    "event": "reasoning_delta",
                                    "data": {"delta": delta},
                                }
                            )
                    elif isinstance(delta, str) and delta:
                        yield emit({"event": "text_delta", "data": {"delta": delta}})
                    continue
                if name == "reasoning_done":
                    if not reasoning_seen:
                        text = data.get("text") or data.get("reasoning_content")
                        if isinstance(text, str) and text:
                            yield emit(
                                {
                                    "event": "reasoning_delta",
                                    "data": {"delta": text},
                                }
                            )
                    reasoning_seen = False
                    continue
                if name in {
                    "output_text_done",
                    "context_usage",
                    "timing_cost",
                    "metadata",
                    "tool_schema_snapshot",
                    "progress_notice",
                }:
                    continue
                if name == "missing_history":
                    ids = data.get("history_ids")
                    if isinstance(ids, list):
                        missing_history_ids.extend(
                            str(item) for item in ids if item
                        )
                    logger.warning("native v5 missing_history: %s", data)
                    continue
                if name == "token_usage":
                    _merge_round_usage(usage_total, usage_context, data)
                    continue
                if name in {"request_wait_in_queue", "queue_continue"}:
                    yield emit(event)
                    continue
                if name == "content_security":
                    yield emit(
                        {"event": "content_security", "data": dict(data)}
                    )
                    continue
                if name == "tool_call_delta":
                    call_id = str(data.get("tool_call_id") or "")
                    if not call_id:
                        continue
                    call = calls.get(call_id)
                    if call is None:
                        call = _V5Call(
                            index=int(data.get("index") or 0), id=call_id
                        )
                        calls[call_id] = call
                        order.append(call_id)
                    if data.get("tool_name"):
                        call.name = str(data.get("tool_name"))
                    if data.get("execution_target"):
                        call.target = str(data.get("execution_target"))
                    raw_delta = data.get("arguments_delta")
                    parsed: Optional[dict[str, Any]] = None
                    if isinstance(raw_delta, str) and raw_delta:
                        try:
                            loaded = json.loads(raw_delta)
                        except ValueError:
                            call.raw_text += raw_delta
                            loaded = None
                        if isinstance(loaded, Mapping):
                            parsed = dict(loaded)
                            call.raw_deltas.append(parsed)
                            _merge_json(call.args_obj, parsed)
                            if "params" in parsed:
                                call.saw_params = True
                    if (
                        call.name == DEFER_TOOL
                        or (call.target == "harness" and call.name != SEARCH_TOOL)
                    ):
                        if not call.started:
                            native_name = str(call.args_obj.get("toolName") or "")
                            mapped, declared = _map_client_tool(
                                native_name, back_map
                            )
                            if (
                                declared
                                and call.saw_params
                                and not _ambiguous_name(native_name, back_map)
                                and not (
                                    internal_tools
                                    and mapped in internal_tools
                                )
                            ):
                                call.started = True
                                call.mapped_name = mapped
                                call.declared = True
                                call.writer = IncrementalParamsWriter()
                                yield emit(
                                    {
                                        "event": "tool_call_start",
                                        "data": {
                                            "tool_call": {
                                                "id": call.id,
                                                "name": mapped,
                                            }
                                        },
                                    }
                                )
                                for item in call.raw_deltas:
                                    params = item.get("params")
                                    if isinstance(params, Mapping):
                                        joined = "".join(
                                            call.writer.apply(params)
                                        )
                                        if joined:
                                            yield emit(
                                                {
                                                    "event": "tool_call_delta",
                                                    "data": {
                                                        "id": call.id,
                                                        "name": mapped,
                                                        "arguments_delta": joined,
                                                    },
                                                }
                                            )
                                current = _streamed_string_params(call)
                                if current:
                                    yield emit(
                                        {
                                            "event": "tool_call_params",
                                            "data": {
                                                "id": call.id,
                                                "name": mapped,
                                                "params": current,
                                            },
                                        }
                                    )
                        else:
                            params = (
                                parsed.get("params")
                                if isinstance(parsed, Mapping)
                                else None
                            )
                            if isinstance(params, Mapping) and call.writer is not None:
                                joined = "".join(call.writer.apply(params))
                                if joined:
                                    yield emit(
                                        {
                                            "event": "tool_call_delta",
                                            "data": {
                                                "id": call.id,
                                                "name": call.mapped_name,
                                                "arguments_delta": joined,
                                            },
                                        }
                                    )
                            if parsed is not None and call.declared and call.mapped_name:
                                current = _streamed_string_params(call)
                                if current:
                                    yield emit(
                                        {
                                            "event": "tool_call_params",
                                            "data": {
                                                "id": call.id,
                                                "name": call.mapped_name,
                                                "params": current,
                                            },
                                        }
                                    )
                    continue
                if name == "tool_call_done":
                    call_id = str(data.get("tool_call_id") or "")
                    call = calls.get(call_id)
                    if call is None:
                        continue
                    call.done = True
                    if (
                        call.name == DEFER_TOOL
                        or (call.target == "harness" and call.name != SEARCH_TOOL)
                    ):
                        if not call.started:
                            native_name = str(call.args_obj.get("toolName") or "")
                            mapped, declared = _map_client_tool(
                                native_name, back_map
                            )
                            if declared and not (
                                internal_tools and mapped in internal_tools
                            ):
                                call.started = True
                                call.mapped_name = mapped
                                call.declared = True
                                call.writer = IncrementalParamsWriter()
                                yield emit(
                                    {
                                        "event": "tool_call_start",
                                        "data": {
                                            "tool_call": {
                                                "id": call.id,
                                                "name": mapped,
                                            }
                                        },
                                    }
                                )
                                for item in call.raw_deltas:
                                    params = item.get("params")
                                    if isinstance(params, Mapping):
                                        joined = "".join(
                                            call.writer.apply(params)
                                        )
                                        if joined:
                                            yield emit(
                                                {
                                                    "event": "tool_call_delta",
                                                    "data": {
                                                        "id": call.id,
                                                        "name": mapped,
                                                        "arguments_delta": joined,
                                                    },
                                                }
                                            )
                        if (
                            call.started
                            and call.writer is not None
                            and not call.finished
                        ):
                            joined = "".join(call.writer.finish())
                            if joined:
                                yield emit(
                                    {
                                        "event": "tool_call_delta",
                                        "data": {
                                            "id": call.id,
                                            "name": call.mapped_name,
                                            "arguments_delta": joined,
                                        },
                                    }
                                )
                            call.finished = True
                            yield emit(
                                {
                                    "event": "tool_call_done",
                                    "data": {
                                        "id": call.id,
                                        "name": call.mapped_name,
                                        "arguments": _final_arguments(call),
                                    },
                                }
                            )
                    continue
                if name == "error":
                    failure = data.get("output_length")
                    if (
                        isinstance(failure, Mapping)
                        and failure.get("partial_history_id")
                        and output_retries < 3
                    ):
                        output_failure = dict(failure)
                        output_error_data = dict(data)
                        continue
                    _raise_v5_error(data)
                if name == "request_completion":
                    completion_status = str(data.get("status") or "")
                    finish_reason = str(data.get("finish_reason") or "")
                    completion_data = dict(data)
                    completed = True
                    continue
                logger.debug(
                    "native v5 event: %s keys=%s",
                    name,
                    sorted(str(key) for key in data.keys())[:12],
                )
        except BaseException as exc:
            if isinstance(exc, native_agent.NativeUnavailable):
                wrap_runtime_error(exc)
            raise

        if output_failure is not None:
            partial_id = str(output_failure.get("partial_history_id") or "")
            source_id = ""
            extra = (output_error_data or {}).get("extra")
            candidates: list[Any] = [
                native_agent.CURRENT_TRAE_REQUEST_ID.get(),
                (output_error_data or {}).get("source_request_id"),
                (output_error_data or {}).get("request_id"),
                (output_error_data or {}).get("v5_output_length_source_request_id"),
                (output_error_data or {}).get("v5_output_length_request_id"),
                output_failure.get("source_request_id"),
                output_failure.get("request_id"),
            ]
            if isinstance(extra, str):
                try:
                    parsed_extra = json.loads(extra)
                    if isinstance(parsed_extra, Mapping):
                        candidates.extend(
                            [
                                parsed_extra.get("source_request_id"),
                                parsed_extra.get("request_id"),
                                parsed_extra.get("v5_output_length_source_request_id"),
                                parsed_extra.get("v5_output_length_request_id"),
                            ]
                        )
                except ValueError:
                    pass
            elif isinstance(extra, Mapping):
                candidates.extend(
                    [
                        extra.get("source_request_id"),
                        extra.get("request_id"),
                        extra.get("v5_output_length_source_request_id"),
                        extra.get("v5_output_length_request_id"),
                    ]
                )
            source_id = next(
                (
                    str(item)
                    for item in candidates
                    if isinstance(item, str) and item
                ),
                "",
            )
            if source_id and partial_id and turn.context_id:
                output_retries += 1
                retry_body: dict[str, Any] = {
                    "context_id": turn.context_id,
                    "history_id_list": list(turn.history_ids),
                    "input": {
                        "output_length_continuation": {
                            "source_request_id": source_id,
                            "partial_history_id": partial_id,
                        }
                    },
                    "turn": turn_identity(),
                    "output_length_recovery_supported": True,
                }
                source_body = editable_body()
                if isinstance(source_body.get("options"), Mapping):
                    retry_body["options"] = dict(source_body["options"])
                if turn.after_compaction:
                    retry_body["after_compaction"] = True
                logger.info(
                    "native v5 output length continuation: partial=%s source=%s",
                    partial_id,
                    source_id,
                )
                current_body = retry_body
                retries = 0
                continue
            logger.warning(
                "native v5 output length recovery unavailable: source=%s partial=%s",
                bool(source_id),
                partial_id,
            )
            if output_error_data is not None:
                _raise_v5_error(output_error_data)
            fail_or_fallback("native v5 output length recovery unavailable")

        if not completed:
            if emitted_any:
                raise UpstreamError(
                    "native v5 stream ended before request_completion",
                    status_code=502,
                    account_fault=False,
                )
            raise native_agent.NativeUnavailable(
                "native v5 stream ended before request_completion"
            )

        if completion_status == "compaction_required":
            compact_ids = [
                str(item)
                for item in (completion_data.get("compact_history_ids") or [])
                if item
            ]
            compact_intent = completion_data.get("compact_prompt_intent")
            if skip:
                # 不执行压缩，带标记重试一次。用户消息原样带标记重发；工具结果
                # 在上游要求压缩的这一轮已经被收下，重发会被拒（5300001），改为
                # 带标记、不重发结果，直接请求继续生成。仍被要求压缩就放弃 V5。
                source_body = editable_body()
                input_obj = source_body.get("input")
                sent_results = isinstance(input_obj, Mapping) and "tool_results" in input_obj
                if compaction_rounds >= 1 or not turn.context_id:
                    logger.warning(
                        "native v5 compaction still required with after_compaction: "
                        "tool_results=%s compact_ids=%d",
                        sent_results,
                        len(compact_ids),
                    )
                    fail_or_fallback(
                        "native v5 compaction still required with after_compaction"
                    )
                compaction_rounds += 1
                if sent_results:
                    current_body = build_resume_body(
                        turn, prompt=_SKIP_COMPACTION_PROMPT, after_compaction=True
                    )
                else:
                    source_body["after_compaction"] = True
                    current_body = native_agent.wire_bytes(source_body)
                logger.info(
                    "native v5 compaction_required skipped: tool_results=%s compact_ids=%d",
                    sent_results,
                    len(compact_ids),
                )
                continue
            if compaction_rounds >= 3:
                fail_or_fallback("native v5 compaction retry limit reached")
            if not turn.context_id or not compact_ids:
                fail_or_fallback(
                    "native v5 compaction_required without context/history"
                )
            source_body = editable_body()
            input_obj = source_body.get("input")
            input_obj = dict(input_obj) if isinstance(input_obj, Mapping) else {}
            compact_body: dict[str, Any] = {
                "context_id": turn.context_id,
                "history_id_list": compact_ids,
                "turn": turn_identity(),
                "prompt_source": {
                    "history_id_list": compact_ids,
                    "input": input_obj,
                    "intent_result": (
                        dict(compact_intent)
                        if isinstance(compact_intent, Mapping)
                        else {}
                    ),
                },
            }
            if isinstance(source_body.get("options"), Mapping):
                compact_body["options"] = dict(source_body["options"])
            try:
                updates = await compact_v5(
                    config,
                    token,
                    user_id,
                    device,
                    compact_body,
                    transport=transport,
                    client=client,
                )
            except BaseException as exc:
                if isinstance(exc, native_agent.NativeUnavailable):
                    wrap_runtime_error(exc)
                raise
            logger.info(
                "native v5 compact finished: histories=%d updates=%d",
                len(compact_ids),
                len(updates),
            )
            # 高上下文下后续工具续接/新轮次仍需携带 after_compaction，否则
            # 服务端会再次要求压缩并返回 5100012。
            turn.after_compaction = True
            turn.history_ids = list(compact_ids)
            allowed_history = set(compact_ids)
            turn.histories = [
                item
                for item in turn.histories
                if str(item.get("history_id") or "") in allowed_history
            ]
            retry_body = {
                "context_id": turn.context_id,
                "history_id_list": list(compact_ids),
                "input": input_obj,
                "turn": turn_identity(),
                "after_compaction": True,
                "output_length_recovery_supported": True,
            }
            if isinstance(source_body.get("options"), Mapping):
                retry_body["options"] = dict(source_body["options"])
            compaction_rounds += 1
            current_body = retry_body
            retries = 0
            continue

        if completion_status == "history_required" or missing_history_ids:
            if history_retries >= 2:
                fail_or_fallback("native v5 history retry limit reached")
            source_body = editable_body()
            requested = source_body.get("history_id_list")
            requested_ids = (
                [str(item) for item in requested]
                if isinstance(requested, list)
                else []
            )
            history_map = {
                str(item.get("history_id") or ""): item
                for item in turn.histories
                if isinstance(item, Mapping)
            }
            inline = [
                history_map[item]
                for item in requested_ids
                if item in history_map
            ]
            if not requested_ids or len(inline) != len(requested_ids):
                fail_or_fallback(
                    "native v5 missing history cannot be recovered inline"
                )
            retry_body = dict(source_body)
            retry_body["histories"] = inline
            logger.info(
                "native v5 history_required retry with %d inline histories",
                len(inline),
            )
            history_retries += 1
            current_body = retry_body
            retries = 0
            continue

        if completion_status and completion_status not in {
            "completed",
            "success",
        }:
            if completion_status == "context_required":
                fail_or_fallback("native v5 context_required")
            raise UpstreamError(
                f"native v5 turn {completion_status}",
                status_code=502,
                account_fault=False,
            )

        if rejected_tools and not calls:
            # 这一轮以 finish_reason=tool_calls 结束，服务端却没有下发任何调用：
            # 模型发出的直接调用全部被拒绝。记下来，重建时追加针对性提醒。
            turn.rejected_tool_names = list(rejected_tools)
            logger.warning(
                "native v5 rejected direct tool calls %s; tools must be called "
                "through ToolSearch and DeferExecuteTool",
                sorted(rejected_tools),
            )

        cloud_calls = [
            calls[call_id]
            for call_id in order
            if calls[call_id].name == SEARCH_TOOL
            or (
                calls[call_id].target == "cloud"
                and calls[call_id].name != DEFER_TOOL
            )
        ]
        pending_calls: list[dict[str, Any]] = []
        unsupported: list[dict[str, Any]] = []
        for call_id in order:
            call = calls[call_id]
            if call in cloud_calls:
                continue
            if call.name == DEFER_TOOL or call.target == "harness":
                native_name = str(call.args_obj.get("toolName") or "")
                mapped, declared = _map_client_tool(native_name, back_map)
                params = call.args_obj.get("params")
                if call.started and call.finished and call.writer is not None:
                    args_json = _final_arguments(call)
                elif isinstance(params, Mapping):
                    args_json = json.dumps(
                        params, ensure_ascii=False, separators=(",", ":")
                    )
                else:
                    args_json = "{}"
                if declared and mapped in declared_names:
                    pending_calls.append(
                        {
                            "id": call.id,
                            "name": mapped,
                            "arguments": args_json,
                            "v5_name": DEFER_TOOL,
                        }
                    )
                else:
                    unsupported.append(
                        {
                            "id": call.id,
                            "name": call.name,
                            "v5_name": DEFER_TOOL,
                            "arguments": args_json,
                        }
                    )

        # 网关内部工具（如历史图片 view_image）不交给下游；同一轮里若还
        # 有云端工具或外部客户端工具，就把已产生的结果暂存到 turn.auto_results，
        # 等外部结果回灌时一起提交。
        internal_pending: list[dict[str, Any]] = []
        external_pending: list[dict[str, Any]] = []
        for item in pending_calls:
            name = str(item.get("name") or "")
            if auto_tool is not None and internal_tools and name in internal_tools:
                internal_pending.append(item)
            else:
                external_pending.append(item)
        auto_results: list[dict[str, Any]] = []
        for item in internal_pending:
            try:
                auto = auto_tool(
                    item, str(item.get("arguments") or "{}")
                ) if auto_tool is not None else None
            except Exception as exc:  # noqa: BLE001
                logger.warning("native v5 auto_tool failed: %s", exc)
                auto = None
            if isinstance(auto, Mapping):
                result = dict(auto)
            else:
                result = tool_result_entry(
                    str(item.get("id") or ""),
                    str(item.get("v5_name") or DEFER_TOOL),
                    "native v5 internal tool unavailable",
                    is_error=True,
                )
            result.setdefault("tool_call_id", item.get("id"))
            result.setdefault(
                "tool_name", item.get("v5_name") or DEFER_TOOL
            )
            auto_results.append(result)

        unsupported_results = [
            tool_result_entry(
                str(item.get("id") or ""),
                str(item.get("v5_name") or DEFER_TOOL),
                native_agent.UNSUPPORTED_TOOL_RESULT,
                is_error=True,
            )
            for item in unsupported
        ]

        def finish_with_pending(
            pending: list[dict[str, Any]], stored: list[dict[str, Any]]
        ) -> dict[str, Any]:
            turn.auto_results = stored
            turn.pending = pending
            turn.completed = True
            out: list[dict[str, Any]] = []
            usage = usage_event()
            if usage:
                out.append(usage)
            out.append(
                {
                    "event": "turn_completion",
                    "data": {"finish_reason": "tool_calls"},
                }
            )
            return out

        if cloud_calls:
            results: list[dict[str, Any]] = []
            try:
                for call in cloud_calls:
                    args_json = json.dumps(
                        call.args_obj, ensure_ascii=False, separators=(",", ":")
                    )
                    response = await invoke_v5(
                        config,
                        token,
                        user_id,
                        device,
                        {
                            "context_id": turn.context_id,
                            "tool_call_id": call.id,
                            "tool_name": call.name,
                            "arguments": args_json,
                        },
                        transport=transport,
                        client=client,
                    )
                    dynamic = response.get("dynamic_tool_names")
                    if isinstance(dynamic, list) and dynamic:
                        logger.info(
                            "native v5 invoke dynamic_tool_names: %s",
                            dynamic[:12],
                        )
                    tool_result = response.get("tool_result")
                    if not isinstance(tool_result, Mapping):
                        raise native_agent.NativeUnavailable(
                            "native v5 invoke response is missing tool_result"
                        )
                    result = dict(tool_result)
                    result.setdefault("tool_call_id", call.id)
                    result.setdefault("tool_name", call.name)
                    results.append(result)
            except BaseException as exc:
                if isinstance(exc, native_agent.NativeUnavailable):
                    wrap_runtime_error(exc)
                raise
            combined = list(auto_results) + results + unsupported_results
            if external_pending:
                logger.info(
                    "native v5 cloud/internal results stored (%d); "
                    "waiting for %d client tool results",
                    len(combined),
                    len(external_pending),
                )
                for event in finish_with_pending(external_pending, combined):
                    yield emit(event)
                return
            current_body = build_continue_body(
                    turn, combined, after_compaction=skip or turn.after_compaction
                )
            retries = 0
            continue

        if internal_pending:
            if rounds >= native_agent.MAX_AUTO_ROUNDS:
                fail_or_fallback("native v5 internal tool retry limit reached")
            combined = list(auto_results) + unsupported_results
            if external_pending:
                logger.info(
                    "native v5 internal tool results stored (%d); "
                    "waiting for %d client tool results",
                    len(combined),
                    len(external_pending),
                )
                for event in finish_with_pending(external_pending, combined):
                    yield emit(event)
                return
            current_body = build_continue_body(
                    turn, combined, after_compaction=skip or turn.after_compaction
                )
            rounds += 1
            retries = 0
            continue

        if (
            unsupported
            and not external_pending
            and rounds < native_agent.MAX_AUTO_ROUNDS
        ):
            logger.info(
                "native v5 called unavailable tools %s; replying on its behalf",
                sorted({str(item.get("name") or "") for item in unsupported}),
            )
            current_body = build_continue_body(
                    turn,
                    unsupported_results,
                    after_compaction=skip or turn.after_compaction,
                )
            rounds += 1
            retries = 0
            continue

        if external_pending:
            if unsupported_results:
                # 外部工具结果还要等客户端；顺带把不可用工具错误结果暂存。
                logger.info(
                    "native v5 stored %d unsupported tool errors with pending calls",
                    len(unsupported_results),
                )
                for event in finish_with_pending(
                    external_pending, unsupported_results
                ):
                    yield emit(event)
                return
            for event in finish_with_pending(external_pending, []):
                yield emit(event)
            return

        turn.pending = []
        turn.completed = True
        usage = usage_event()
        if usage:
            yield emit(usage)
        yield emit(
            {"event": "done", "data": {"finish_reason": finish_reason or "stop"}}
        )
        return
