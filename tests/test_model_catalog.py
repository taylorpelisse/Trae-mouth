from __future__ import annotations

import json
import time

import httpx

from app.accounts.models import build_device
from app.api.openai_routes import _REASONING_RANKS
from app.upstream import model_catalog
from app.upstream.model_catalog import CatalogCache, fetch_catalog

RANKS = _REASONING_RANKS


def handler(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/api/remote/v1/models"):
        function = request.url.params.get("functions") or ""
        if function == "solo_agent_remote":
            model = {
                "name": "glm-5.4",
                "display_name": "GLM-5.4",
                "multimodal": True,
                "max_mode": True,
                "context_window_tokens": {"dev": 256000, "max": 1000000},
                "reasoning_effort_config": {
                    "support_thinking": True,
                    "options": ["light", "high"],
                    "default_level": "high",
                },
                "features": json.dumps(
                    {"consumption_rate": {"enable": True, "data": {"rate": 0.8}}}
                ),
                "config_source": 1,
            }
        elif function == "solo_work_remote":
            model = {
                "name": "glm-5.4",
                "display_name": "GLM-5.4",
                "multimodal": True,
                "max_mode": False,
                "context_window_tokens": {"dev": 256000, "max": 0},
                "reasoning_effort_config": {
                    "support_thinking": False,
                    "options": None,
                    "default_level": "",
                },
                "features": "{}",
                "config_source": 1,
            }
        else:
            model = {
                "name": "Doubao-Seed-2.1-Turbo",
                "display_name": "Seed-2.1-Turbo",
                "multimodal": True,
                "max_mode": False,
                "context_window_tokens": {"dev": 232768, "max": 0},
                "reasoning_effort_config": {
                    "support_thinking": False,
                    "options": None,
                    "default_level": "",
                },
                "features": "{}",
                "config_source": 1,
            }
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"list": [{"function": function, "models": [model]}]},
            },
        )

    if request.url.path.endswith("/api/ide/v1/get_detail_param"):
        body = json.loads(request.content)
        function = body.get("function")
        if function == "chat_v3":
            rows = [
                {
                    "config_name": "glm-5.4",
                    "config_source": 1,
                    "usage": "chat_completion",
                    "context_window_tokens": {"dev": 116000},
                    "display_config": {
                        "display_name": "GLM-5.4 IDE",
                        "multimodal": False,
                        "model_capability": "reasoning_model",
                        "max_mode": False,
                    },
                    "model_detail_list": [
                        {
                            "model_name": "glm-5.4__dev",
                            "max_tokens": 16000,
                            "prompt_max_tokens": 100000,
                            "model_entitlement_usage_cost": 1,
                        },
                        {
                            "model_name": "glm-5.4__max",
                            "max_tokens": 64000,
                            "prompt_max_tokens": 936000,
                            "model_entitlement_usage_cost": 1,
                        },
                    ],
                }
            ]
        else:
            rows = [
                {
                    "config_name": "solo-model",
                    "config_source": 1,
                    "usage": "chat_completion",
                    "context_window_tokens": {"dev": 200000},
                    "display_config": {
                        "display_name": "Solo Model",
                        "multimodal": True,
                        "model_capability": "chat_model",
                        "max_mode": False,
                    },
                    "model_detail_list": [
                        {
                            "model_name": "solo-model__dev",
                            "max_tokens": 32000,
                            "prompt_max_tokens": 168000,
                            "model_entitlement_usage_cost": 1,
                        }
                    ],
                }
            ]
        return httpx.Response(200, json={"config_info_list": rows})

    return httpx.Response(404, text="not found")


def test_fetch_catalog_groups_and_capabilities(config) -> None:
    device = build_device()
    catalog = fetch_catalog(
        config,
        "token",
        "user-1",
        device,
        transport=httpx.MockTransport(handler),
    )
    groups = catalog["groups"]
    assert set(groups) == {"ide", "solo", "remote", "work"}
    assert catalog["model_count"] == 4

    ide = groups["ide"]["models"][0]
    assert ide["config_name"] == "glm-5.4"
    assert ide["context_window"] == 116000
    assert ide["max_output"] == 64000
    assert ide["max_context"] == 936000
    assert ide["multimodal"] is False
    assert ide["reasoning"]["supported"] is True
    assert ide["reasoning"]["levels"] == ["light", "high"]
    assert ide["reasoning"]["source"] == "web_catalog"
    assert ide["provider_models"] == ["glm-5.4__dev", "glm-5.4__max"]

    remote = groups["remote"]["models"][0]
    assert remote["context_window"] == 256000
    assert remote["max_context"] == 1000000
    assert remote["max_output"] is None
    assert remote["max_mode"] is True
    assert remote["reasoning"]["levels"] == ["light", "high"]
    assert remote["usage_cost"] == 0.8

    work = groups["work"]["models"][0]
    assert work["context_window"] == 256000
    assert work["max_mode"] is False
    assert work["reasoning"]["supported"] is False

    solo = groups["solo"]["models"][0]
    assert solo["max_output"] == 32000
    assert solo["multimodal"] is True
    assert groups["solo"]["functions"] == ["solo_agent", "builder_v3"]


def test_ide_entry_ignores_unroutable_bare_variant_context() -> None:
    """裸名变体（无 __dev/__max 后缀）不会被路由，不能抬高上下文预算。

    实测 deepseek-v4.1-flash 的裸名变体 prompt_max_tokens=2097152，
    resolve_model 只会选 __dev / __max，若把 2M 算进上下文，模型页会
    显示 2.1M，历史预算也会按 2M 放行，长会话会撞上游压缩线。
    """

    entry = model_catalog._ide_entry(
        {
            "config_name": "deepseek-v4.1-flash",
            "config_source": 1,
            "usage": "chat_completion",
            "context_window_tokens": {"dev": 116000, "max": 0},
            "display_config": {"display_name": "DeepSeek-V4.1-Flash"},
            "model_detail_list": [
                {
                    "model_name": "deepseek-v4.1-flash__dev",
                    "max_tokens": 16000,
                    "prompt_max_tokens": 100000,
                },
                {
                    "model_name": "deepseek-v4.1-flash__max",
                    "max_tokens": 64000,
                    "prompt_max_tokens": 936000,
                },
                {
                    "model_name": "deepseek-v4.1-flash",
                    "prompt_max_tokens": 2097152,
                },
            ],
        },
        "chat_v3",
        "ide",
    )
    assert entry is not None
    assert entry.prompt_max_tokens == 936000
    assert entry.max_context == 936000
    assert entry.max_output == 64000
    # 裸名变体仍保留在 provider_models 里：路由选择不依赖它的上限
    assert "deepseek-v4.1-flash" in entry.provider_models


def test_catalog_cache() -> None:
    cache = CatalogCache(ttl=60)
    assert cache.get("ide") is None
    cache.put("ide", {"ok": True})
    assert cache.get("ide") == {"ok": True}
    cache.invalidate()
    assert cache.get("ide") is None


def test_catalog_cache_persists_across_instances(tmp_path) -> None:
    """快照落在 SQLite 里，重启后不用重拉。"""
    from app.db import Database

    db = Database(tmp_path / "cache.db")
    db.migrate()
    cache = CatalogCache(db, ttl=60)
    cache.put("ide", {"groups": {"ide": {"model_count": 2}}, "fetched_at": 123}, "acct")
    again = CatalogCache(db, ttl=60)
    assert again.get("ide")["groups"]["ide"]["model_count"] == 2
    assert again.fetched_at("ide") == 123
    assert again.account_id("ide") == "acct"


def _single_rows(function: str) -> list[dict]:
    """逐个功能查询时的返回，用来拼出批量接口的应答。"""
    request = httpx.Request(
        "POST",
        "https://trae-api-cn.mchost.guru/api/ide/v1/get_detail_param",
        json={"function": function},
    )
    return handler(request).json()["config_info_list"]


def _batch_transport(seen: list[str], working: bool = True) -> httpx.MockTransport:
    def inner(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path.endswith(model_catalog.IDE_BATCH_PATH):
            if not working:
                return httpx.Response(500, text="batch unavailable")
            functions = json.loads(request.content)["functions"]
            return httpx.Response(
                200,
                json={
                    "function_configs": [
                        {"function": item, "config_info_list": _single_rows(item)}
                        for item in functions
                    ]
                },
            )
        return handler(request)

    return httpx.MockTransport(inner)


def test_fetch_catalog_uses_one_batch_request_for_ide(config) -> None:
    seen: list[str] = []
    catalog = model_catalog.fetch_catalog(
        config, "token", "user-1", build_device(),
        transport=_batch_transport(seen),
    )
    single_seen: list[str] = []
    reference = model_catalog.fetch_catalog(
        config, "token", "user-1", build_device(),
        transport=_batch_transport(single_seen, working=False),
    )

    # IDE 部分只发一个请求，结果与逐个功能查询完全相同
    assert seen.count(model_catalog.IDE_BATCH_PATH) == 1
    assert len(seen) == 3  # 批量目录 1 个 + Web 目录 2 个
    # 批量接口不可用时：2 个 Web + 1 次失败的批量 + 3 个逐个查询
    assert len(single_seen) == 6
    for group in ("ide", "solo", "remote", "work"):
        assert catalog["groups"][group] == reference["groups"][group]


def test_fetch_catalog_falls_back_to_per_function_queries(config) -> None:
    seen: list[str] = []
    catalog = model_catalog.fetch_catalog(
        config, "token", "user-1", build_device(),
        transport=_batch_transport(seen, working=False),
    )

    assert len([path for path in seen if path.endswith("/get_detail_param")]) == 3
    assert catalog["groups"]["ide"]["models"][0]["config_name"] == "glm-5.4"
    assert catalog["groups"]["solo"]["models"][0]["config_name"] == "solo-model"


def test_fetch_catalog_can_skip_web(config) -> None:
    seen: list[str] = []
    catalog = model_catalog.fetch_catalog(
        config, "token", "user-1", build_device(),
        transport=_batch_transport(seen),
        include_web=False,
    )

    assert set(catalog["groups"]) == {"ide", "solo"}
    assert seen == [model_catalog.IDE_BATCH_PATH]


def test_catalog_cache_scopes_have_separate_ttl() -> None:
    """IDE 快照按天过期，Web 快照按周过期。"""
    cache = CatalogCache(ttl=100, web_ttl=1000)
    assert not cache.fresh(model_catalog.IDE_SCOPE)
    cache.put(model_catalog.IDE_SCOPE, {"ok": True})
    assert cache.fresh(model_catalog.IDE_SCOPE)
    # 刚写入的 IDE 快照不能算 Web 快照
    assert not cache.fresh(model_catalog.WEB_SCOPE)

    cache.put(model_catalog.WEB_SCOPE, {"ok": True})
    assert cache.fresh(model_catalog.WEB_SCOPE)
    # 把写入时间推早到 IDE 已过期、Web 未过期
    cache._data[model_catalog.IDE_SCOPE] = (int(time.time()) - 500, {"ok": True}, "")
    cache._data[model_catalog.WEB_SCOPE] = (int(time.time()) - 500, {"ok": True}, "")
    assert not cache.fresh(model_catalog.IDE_SCOPE)
    assert cache.fresh(model_catalog.WEB_SCOPE)


def test_catalog_cache_refresh_guard() -> None:
    cache = CatalogCache(ttl=100)
    assert cache.begin_refresh() is True
    assert cache.begin_refresh() is False
    cache.end_refresh()
    assert cache.begin_refresh() is True


def test_openai_effort_uses_openai_vocabulary() -> None:
    assert model_catalog.openai_effort("light", RANKS) == "low"
    assert model_catalog.openai_effort("LIGHT", RANKS) == "low"
    assert model_catalog.openai_effort("high", RANKS) == "high"
    assert model_catalog.openai_effort("extra_high", RANKS) == "xhigh"
    # 表里没有的写法原样保留，不臆造
    assert model_catalog.openai_effort("turbo", RANKS) == "turbo"
    assert model_catalog.openai_effort("", RANKS) == ""


def test_to_openai_model_follows_common_gateway_fields() -> None:
    model = {
        "config_name": "glm",
        "display_name": "GLM",
        "provider_models": ["glm__dev", "glm__max"],
        "context_window": 116000,
        "max_context": 1000000,
        "max_output": 64000,
        "multimodal": True,
        "usage_cost": 0.5,
        "reasoning": {
            "supported": True,
            "levels": ["light", "high", "extra_high"],
            "default": "high",
            "source": "ide",
        },
    }

    entry = model_catalog.to_openai_model(
        model, "glm", tools=True, ranks=RANKS, created=1700000000
    )

    assert entry == {
        "id": "glm",
        "object": "model",
        "created": 1700000000,
        "owned_by": "trae",
        "name": "GLM",
        "context_length": 1000000,
        "context_window": 1000000,
        "max_output_tokens": 64000,
        "architecture": {
            "input_modalities": ["text", "image"],
            "output_modalities": ["text"],
        },
        "top_provider": {"context_length": 1000000, "max_completion_tokens": 64000},
        "supported_parameters": [
            "parallel_tool_calls",
            "reasoning_effort",
            "tool_choice",
            "tools",
        ],
        "reasoning": {
            "supported": True,
            "supported_efforts": ["low", "high", "xhigh"],
            "default_effort": "high",
        },
    }
    text = json.dumps(entry)
    for private in (
        "account_ids",
        "provider_models",
        "usage_cost",
        "config_name",
        "config_source",
        "functions",
        "source",
    ):
        assert private not in text


def test_to_openai_model_without_reasoning_or_tools() -> None:
    model = {
        "config_name": "plain",
        "context_window": 32000,
        "reasoning": {"supported": False, "levels": [], "default": ""},
    }

    entry = model_catalog.to_openai_model(
        model, "work/plain", tools=False, ranks=RANKS
    )

    assert "reasoning" not in entry
    assert entry["supported_parameters"] == []
    assert entry["context_length"] == 32000
    assert entry["context_window"] == 32000
    assert entry["max_output_tokens"] is None
    assert entry["top_provider"]["max_completion_tokens"] is None
    assert entry["architecture"]["input_modalities"] == ["text"]
    # 没有展示名时用模型 id
    assert entry["name"] == "work/plain"
