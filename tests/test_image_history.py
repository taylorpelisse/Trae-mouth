from __future__ import annotations

from app.api.openai_routes import _image_scope
from app.db import Database
from app.image_history import ImageHistoryStore
from app.upstream import native_agent


def test_store_append_and_lookup(tmp_path) -> None:
    db = Database(tmp_path / "images.db")
    db.migrate()
    store = ImageHistoryStore(db)
    assert store.append("", [("a", "image/png")]) == []
    assert store.append("k", [("a", "image/png"), ("b", "image/jpeg")]) == [1, 2]
    assert store.append("k", [("c", "image/png")]) == [3]
    assert [item["seq"] for item in store.list("k")] == [1, 2, 3]
    assert store.get("k", 2)["image_id"] == "b"
    # 同一张图跨轮重发时复用原序号，不重复追加
    assert store.append("k", [("b", "image/jpeg")]) == []
    assert [item["seq"] for item in store.list("k")] == [1, 2, 3]
    store.clear("k")
    assert store.list("k") == []


def test_commit_body_attaches_images() -> None:
    body = native_agent.build_commit_body(
        conversation_id="c",
        task_id="t",
        request_seq=2,
        pending=[{"id": "call-1", "name": "view_image", "agent_run_id": "r"}],
        contents={"call-1": "已查看"},
        user_id="u",
        device_id="d",
        images={"call-1": [{"url": "img-1", "media_type": "image/png"}]},
    )
    result = body["toolcall_results"][0]
    assert result["images"] == [{"url": "img-1", "media_type": "image/png"}]


def test_render_messages_labels_history_refs() -> None:
    text = native_agent.render_messages(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "一"},
                    {"type": "image_url", "image_url": {"url": "x"}},
                ],
            },
            {"role": "assistant", "content": "红"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "二"},
                    {"type": "image_url", "image_url": {"url": "y"}},
                ],
            },
        ],
        image_refs=[{"seq": 1, "image_id": "img-1", "media_type": "image/png"}],
    )
    assert "[历史图片 #1]" in text
    assert "[历史图片（已省略）]" not in text


def test_view_image_entry_shape() -> None:
    entry = native_agent.view_image_entry()
    assert entry["name"] == native_agent.VIEW_IMAGE_NAME
    assert "index" in entry["input_schema"]


def test_image_scope_separates_clients() -> None:
    key = "conversation"
    assert _image_scope(key, True, "1.1.1.1") == _image_scope(key, True, "2.2.2.2")
    assert _image_scope(key, False, "1.1.1.1") != _image_scope(key, False, "2.2.2.2")
    assert _image_scope(key, False, "1.1.1.1") == _image_scope(key, False, "1.1.1.1")
    assert _image_scope(key, False, "") == key


def test_stale_images_are_dropped(tmp_path) -> None:
    db = Database(tmp_path / "images-ttl.db")
    db.migrate()
    store = ImageHistoryStore(db)
    store.append("k", [("a", "image/png")])
    with db.tx() as conn:
        conn.execute(
            "UPDATE conversation_images SET created_at = 0 WHERE conversation_key = 'k'"
        )
    assert store.list("k", ttl=3600) == []
