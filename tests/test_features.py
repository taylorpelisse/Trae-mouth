from __future__ import annotations

import json

from app import features
from app.api import openai_routes
from tests.test_admin_console import make_chat_client, prepare, sse, setup_admin


def test_model_alias_normalize_and_resolve() -> None:
    items = features.normalize(
        [
            {"alias": "claude-sonnet-4-5", "target": "ide-test-model", "note": "Claude Code"},
            {"alias": "gpt-5-codex", "target": "ide-test-model", "note": ""},
        ]
    )
    assert [item["alias"] for item in items] == ["claude-sonnet-4-5", "gpt-5-codex"]


def test_model_alias_rejects_bad_input() -> None:
    for items in (
        [{"alias": "", "target": "ide-test-model", "note": ""}],
        [{"alias": "a b", "target": "ide-test-model", "note": ""}],
        [{"alias": "r/x", "target": "ide-test-model", "note": ""}],
        [{"alias": "x", "target": "", "note": ""}],
    ):
        try:
            features.normalize(items)
        except features.AliasError:
            continue
        raise AssertionError(f"expected AliasError for {items}")

    for items in (
        [
            {"alias": "Same", "target": "ide-test-model", "note": ""},
            {"alias": "same", "target": "ide-test-model", "note": ""},
        ],
    ):
        try:
            features.normalize(items)
        except features.AliasError:
            continue
        raise AssertionError("expected AliasError for duplicate alias")


def test_model_alias_api_roundtrip(config) -> None:
    content = sse(("output", {"response": "ok"}), ("done", {"finish_reason": "stop"}))
    app, client = make_chat_client(config, content, [])
    with client:
        headers = setup_admin(client)
        empty = client.get("/admin/api/features/model-aliases", headers=headers).json()
        assert empty["items"] == []

        saved = client.post(
            "/admin/api/features/model-aliases",
            headers=headers,
            json={
                "items": [
                    {
                        "alias": "claude-sonnet-4-5",
                        "target": "ide-test-model",
                        "note": "Claude Code",
                    }
                ]
            },
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["count"] == 1

        listed = client.get("/admin/api/features/model-aliases", headers=headers).json()
        assert listed["items"][0]["target"] == "ide-test-model"

        bad = client.post(
            "/admin/api/features/model-aliases",
            headers=headers,
            json={"items": [{"alias": "a/b", "target": "ide-test-model", "note": ""}]},
        )
        assert bad.status_code == 400
        # 非法输入不能覆盖已保存的配置
        listed = client.get("/admin/api/features/model-aliases", headers=headers).json()
        assert listed["count"] == 1


def test_chat_resolves_alias_when_model_missing(config) -> None:
    content = sse(("output", {"response": "ok"}), ("done", {"finish_reason": "stop"}))
    app, client = make_chat_client(config, content, [])
    with client:
        headers = setup_admin(client)
        prepare(app, client)
        client.post(
            "/admin/api/features/model-aliases",
            headers=headers,
            json={
                "items": [
                    {"alias": "claude-sonnet-4-5", "target": "ide-test-model", "note": ""}
                ]
            },
        )
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["choices"][0]["message"]["content"] == "ok"
        # 别名指向的真实模型生效（测试目录带 max_mode，实际取 __max 变体）
        assert response.json()["trae"]["provider_model"].startswith("test-model")


def test_real_model_name_wins_over_alias(config) -> None:
    content = sse(("output", {"response": "ok"}), ("done", {"finish_reason": "stop"}))
    app, client = make_chat_client(config, content, [])
    with client:
        headers = setup_admin(client)
        prepare(app, client)
        # 别名与真实模型同名时，真实模型优先，不被别名遮蔽
        client.post(
            "/admin/api/features/model-aliases",
            headers=headers,
            json={
                "items": [
                    {"alias": "ide-test-model", "target": "ide-not-exist", "note": ""}
                ]
            },
        )
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "ide-test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert response.status_code == 200, response.text


def test_alias_not_listed_in_models(config) -> None:
    content = sse(("output", {"response": "ok"}), ("done", {"finish_reason": "stop"}))
    app, client = make_chat_client(config, content, [])
    with client:
        headers = setup_admin(client)
        prepare(app, client)
        client.post(
            "/admin/api/features/model-aliases",
            headers=headers,
            json={
                "items": [
                    {"alias": "claude-sonnet-4-5", "target": "ide-test-model", "note": ""}
                ]
            },
        )
        models = client.get("/v1/models", headers={"Authorization": "Bearer test-key"})
        assert models.status_code == 200
        ids = [item["id"] for item in models.json()["data"]]
        assert "ide-test-model" in ids
        assert "claude-sonnet-4-5" not in ids
