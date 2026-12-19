"""请求指纹清洗：转发前改写请求里的第三方客户端身份声明。

上游可能按请求内容识别下游客户端（Claude Code / Codex / Cline 等）。这里只
处理系统提示和工具描述里的客户端名称，按「原文 → 改写」逐字替换；用户消息、
历史对话和工具结果原样转发，代码文件内容不会被改动。

内置默认规则始终生效；自定义规则存在 settings 表的 ``feature:fingerprint_rules``，
可以覆盖内置规则的改写结果、追加新规则，或停用某条内置规则。单实例直接用
模块级缓存，保存后对下一条请求生效。
"""

from __future__ import annotations

import json
import threading
from typing import Any, Mapping

SETTING_KEY = "feature:fingerprint_rules"
MAX_ENTRIES = 200
MAX_SOURCE = 80
MAX_TARGET = 200

# 顺序即应用顺序：更具体的名称排在前面
BUILTIN_RULES: tuple[tuple[str, str], ...] = (
    ("Claude Code", "the coding assistant"),
    ("OpenAI Codex", "the coding assistant"),
    ("Codex CLI", "the coding assistant"),
    ("Codex", "the coding assistant"),
    ("Roo Code", "the coding assistant"),
    ("Roo Cline", "the coding assistant"),
    ("Kilo Code", "the coding assistant"),
    ("Cline", "the coding assistant"),
    ("Gemini CLI", "the coding assistant"),
    ("OpenCode", "the coding assistant"),
    ("opencode", "the coding assistant"),
    ("DeepSeek Harness", "the coding assistant"),
    ("Aider", "the coding assistant"),
    ("Kiro", "the coding assistant"),
    ("Qoder", "the coding assistant"),
    ("Goose", "the coding assistant"),
)
NEUTRAL = BUILTIN_RULES[0][1]

SYSTEM_ROLES = {"system", "developer"}

_lock = threading.Lock()
_custom: list[dict[str, Any]] = []
# 多 worker 同步用：记住读取来源与上次原文，内容变化时重新载入
_db: Any = None
_last_raw: str | None = None


class RuleError(ValueError):
    """规则配置不合法。"""


def _clean(item: Mapping[str, Any]) -> dict[str, Any]:
    source = str(item.get("source") or "").strip()
    target = str(item.get("target") or "").strip()
    if not source:
        raise RuleError("原文不能为空")
    if len(source) > MAX_SOURCE:
        raise RuleError(f"原文 {source!r} 过长，最长 {MAX_SOURCE} 字符")
    if len(target) > MAX_TARGET:
        raise RuleError(f"原文 {source!r} 的改写过长，最长 {MAX_TARGET} 字符")
    return {
        "source": source,
        "target": target,
        "disabled": bool(item.get("disabled")),
    }


def normalize(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        raise RuleError("规则列表必须是数组")
    if len(items) > MAX_ENTRIES:
        raise RuleError(f"规则最多 {MAX_ENTRIES} 条")
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in items:
        if not isinstance(raw, Mapping):
            raise RuleError("规则条目格式不正确")
        item = _clean(raw)
        if item["source"] in seen:
            raise RuleError(f"原文 {item['source']!r} 重复")
        seen.add(item["source"])
        result.append(item)
    return result


def builtin_rules() -> list[dict[str, str]]:
    return [{"source": source, "target": target} for source, target in BUILTIN_RULES]


def effective_rules(custom: Any = None) -> list[dict[str, str]]:
    """合并后的生效规则：内置规则按原顺序保留，自定义按原文覆盖、停用或追加。"""

    if custom is None:
        with _lock:
            custom = [dict(item) for item in _custom]
    by_source = {item["source"]: item for item in custom}
    builtin_sources = {source for source, _ in BUILTIN_RULES}
    merged: list[dict[str, str]] = []
    for source, target in BUILTIN_RULES:
        item = by_source.get(source)
        if item is not None and item.get("disabled"):
            continue
        if item is None:
            merged.append({"source": source, "target": target, "origin": "builtin"})
        else:
            merged.append(
                {"source": source, "target": item["target"], "origin": "custom"}
            )
    for item in custom:
        if item.get("disabled") or item["source"] in builtin_sources:
            continue
        merged.append(
            {"source": item["source"], "target": item["target"], "origin": "custom"}
        )
    return merged


def rewrite(text: str, rules: Any = None) -> str:
    """按顺序逐字替换；没有命中时返回原字符串对象。"""

    pairs = rules if rules is not None else effective_rules()
    for rule in pairs:
        source = rule["source"]
        if source and source in text:
            text = text.replace(source, rule["target"])
    return text


def _rewrite_schema(node: Any, rules: list[dict[str, str]]) -> None:
    """工具参数结构里的 description 也可能写到客户端名称。"""

    if isinstance(node, dict):
        description = node.get("description")
        if isinstance(description, str):
            node["description"] = rewrite(description, rules)
        for value in node.values():
            _rewrite_schema(value, rules)
    elif isinstance(node, list):
        for value in node:
            _rewrite_schema(value, rules)


def clean_request(messages: Any, tools: Any, rules: Any = None) -> int:
    """就地改写系统提示和工具描述，返回改写的字段数。"""

    pairs = rules if rules is not None else effective_rules()
    if not pairs:
        return 0
    changed = 0
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        if str(message.get("role") or "").lower() not in SYSTEM_ROLES:
            continue
        content = message.get("content")
        if isinstance(content, str):
            text = rewrite(content, pairs)
            if text != content:
                message["content"] = text
                changed += 1
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    text = rewrite(part["text"], pairs)
                    if text != part["text"]:
                        part["text"] = text
                        changed += 1
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function")
        function = function if isinstance(function, dict) else tool
        description = function.get("description")
        if isinstance(description, str):
            text = rewrite(description, pairs)
            if text != description:
                function["description"] = text
                changed += 1
        _rewrite_schema(function.get("parameters"), pairs)
    return changed


def load(db: Any) -> None:
    """启动时载入自定义规则；存量数据不合法时按空配置处理，不影响服务启动。"""

    global _custom, _db, _last_raw
    _db = db
    try:
        raw = db.get_setting(SETTING_KEY)
    except Exception:
        raw = ""
    _last_raw = raw
    items: list[dict[str, Any]] = []
    if raw:
        try:
            items = normalize(json.loads(raw))
        except (ValueError, TypeError):
            items = []
    with _lock:
        _custom = items


def refresh() -> None:
    """多 worker 时由后台同步循环调用：设置表里的规则变了就重新载入。"""

    if _db is None:
        return
    try:
        raw = _db.get_setting(SETTING_KEY)
    except Exception:
        return
    if raw != _last_raw:
        load(_db)


def list_rules() -> dict[str, Any]:
    with _lock:
        custom = [dict(item) for item in _custom]
    return {
        "builtin": builtin_rules(),
        "custom": custom,
        "effective": effective_rules(custom),
    }


def save(db: Any, items: Any) -> dict[str, Any]:
    normalized = normalize(items)
    raw = json.dumps(normalized, ensure_ascii=False)
    db.set_setting(SETTING_KEY, raw)
    global _custom, _db, _last_raw
    _db = db
    _last_raw = raw
    with _lock:
        _custom = [dict(item) for item in normalized]
    return list_rules()
