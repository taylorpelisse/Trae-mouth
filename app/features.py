"""功能页的后端能力：模型别名映射。

别名只做请求侧兼容：真实模型名优先，只有在目录里找不到时才按别名回退，
避免遮蔽已有模型。别名不进入 ``/v1/models`` 列表，客户端看到的仍是真实
模型 ID。配置存在 settings 表的 ``feature:model_aliases``，单实例直接用
模块级缓存，写入即刷新。
"""

from __future__ import annotations

import json
import re
import threading
from typing import Any, Mapping

SETTING_KEY = "feature:model_aliases"
MAX_ENTRIES = 200
MAX_ALIAS = 64
MAX_TARGET = 128
MAX_NOTE = 200

# 别名会拼进模型名，不能带空白和斜杠：斜杠与 r/、work/、solo/ 通道前缀冲突。
_ALIAS_RE = re.compile(r"^[^\s/]{1,%d}$" % MAX_ALIAS)

_lock = threading.Lock()
_entries: list[dict[str, str]] = []
# 多 worker 同步用：记住读取来源与上次原文，内容变化时重新载入
_db: Any = None
_last_raw: str | None = None


class AliasError(ValueError):
    """别名配置不合法。"""


def _clean(item: Mapping[str, Any]) -> dict[str, str]:
    alias = str(item.get("alias") or "").strip()
    target = str(item.get("target") or "").strip()
    note = str(item.get("note") or "").strip()
    if not alias:
        raise AliasError("别名不能为空")
    if not _ALIAS_RE.match(alias):
        raise AliasError(f"别名 {alias!r} 含有空白或斜杠，最长 {MAX_ALIAS} 字符")
    if not target:
        raise AliasError(f"别名 {alias!r} 没有目标模型")
    if len(target) > MAX_TARGET:
        raise AliasError(f"别名 {alias!r} 的目标模型过长")
    if len(note) > MAX_NOTE:
        raise AliasError(f"别名 {alias!r} 的备注过长")
    return {"alias": alias, "target": target, "note": note}


def normalize(items: Any) -> list[dict[str, str]]:
    if not isinstance(items, list):
        raise AliasError("别名列表必须是数组")
    if len(items) > MAX_ENTRIES:
        raise AliasError(f"别名最多 {MAX_ENTRIES} 条")
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in items:
        if not isinstance(raw, Mapping):
            raise AliasError("别名条目格式不正确")
        item = _clean(raw)
        key = item["alias"].lower()
        if key in seen:
            raise AliasError(f"别名 {item['alias']!r} 重复")
        seen.add(key)
        result.append(item)
    return result


def load(db: Any) -> None:
    """启动时载入别名；存量数据不合法时按空配置处理，不影响服务启动。"""
    global _entries, _db, _last_raw
    _db = db
    try:
        raw = db.get_setting(SETTING_KEY)
    except Exception:
        raw = ""
    _last_raw = raw
    items: list[dict[str, str]] = []
    if raw:
        try:
            items = normalize(json.loads(raw))
        except (ValueError, TypeError):
            items = []
    with _lock:
        _entries = items


def refresh() -> None:
    """多 worker 时由后台同步循环调用：设置表里的别名变了就重新载入。"""

    if _db is None:
        return
    try:
        raw = _db.get_setting(SETTING_KEY)
    except Exception:
        return
    if raw != _last_raw:
        load(_db)


def list_entries() -> list[dict[str, str]]:
    with _lock:
        return [dict(item) for item in _entries]


def save(db: Any, items: Any) -> list[dict[str, str]]:
    normalized = normalize(items)
    raw = json.dumps(normalized, ensure_ascii=False)
    db.set_setting(SETTING_KEY, raw)
    global _entries, _db, _last_raw
    _db = db
    _last_raw = raw
    with _lock:
        _entries = [dict(item) for item in normalized]
    return [dict(item) for item in normalized]


def resolve(model: str) -> str:
    """按别名找出目标模型；没有匹配时返回空串。"""

    key = str(model or "").strip().lower()
    if not key:
        return ""
    with _lock:
        for item in _entries:
            if item["alias"].lower() == key:
                return item["target"]
    return ""
