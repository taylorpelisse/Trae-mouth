from __future__ import annotations

from app.db import Database
from app.model_health import (
    STATUS_BUSY,
    STATUS_NORMAL,
    STATUS_SMOOTH,
    STATUS_UNKNOWN,
    ModelHealthStore,
    classify,
    collect_models,
)


def test_classify_thresholds() -> None:
    assert classify(None, None) == STATUS_UNKNOWN
    assert classify(1200, None) == STATUS_SMOOTH
    assert classify(1200, 50) == STATUS_NORMAL
    assert classify(5000, None) == STATUS_NORMAL
    assert classify(5000, 600) == STATUS_BUSY
    assert classify(12000, None) == STATUS_BUSY


def test_collect_models_filters_channels() -> None:
    catalog = {
        "groups": {
            "ide": {"models": [{"config_name": "a"}, {"config_name": "b"}]},
            "remote": {"models": [{"config_name": "c"}]},
        }
    }
    assert [item["id"] for item in collect_models(catalog)] == ["ide-a", "ide-b"]
    assert [item["id"] for item in collect_models(catalog, global_ide=False)] == [
        "ide-a",
        "ide-b",
        "remote-c",
    ]
    assert collect_models(None) == []


def test_store_roundtrip(tmp_path) -> None:
    db = Database(tmp_path / "health.db")
    db.migrate()
    store = ModelHealthStore(db)
    assert store.enabled() is False
    store.set_enabled(True)
    assert store.enabled() is True

    store.save("model-1", "Model 1", STATUS_BUSY, 1234, 900, "")
    items = store.items()
    assert items["model-1"]["status"] == STATUS_BUSY
    assert items["model-1"]["first_token_ms"] == 1234
    assert items["model-1"]["queue_position"] == 900
    assert store.checked_at() > 0

    store.save("model-1", "Model 1", STATUS_SMOOTH, 800, None, "")
    assert store.items()["model-1"]["status"] == STATUS_SMOOTH
