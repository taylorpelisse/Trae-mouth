from __future__ import annotations

from fastapi.testclient import TestClient

from app import main as main_module
from app.main import create_app


def setup_admin(client: TestClient) -> dict[str, str]:
    response = client.post(
        "/admin/api/setup", json={"username": "admin", "password": "password123"}
    )
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.cookies.get("tm_csrf", "")}


def test_restart_endpoint_starts_helper(config, monkeypatch) -> None:
    calls: list[tuple[object, object]] = []
    monkeypatch.setattr(main_module.restart_module, "in_container", lambda: False)

    def fake_restart(cfg: object, db: object, **kwargs: object) -> bool:
        calls.append((cfg, db))
        return True

    monkeypatch.setattr(
        main_module.restart_module, "request_restart", fake_restart
    )
    app = create_app(config)
    with TestClient(app) as client:
        headers = setup_admin(client)
        response = client.post("/admin/api/restart", headers=headers)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ok"] is True
        assert data["restarting"] is True
        assert data["boot_id"] == main_module.BOOT_ID
        assert len(calls) == 1

        instance = client.get("/admin/api/instance", headers=headers).json()
        assert instance["boot_id"] == main_module.BOOT_ID
        assert instance["workers"] == 1



def test_restart_endpoint_reports_busy(config, monkeypatch) -> None:
    monkeypatch.setattr(main_module.restart_module, "in_container", lambda: False)
    monkeypatch.setattr(
        main_module.restart_module,
        "request_restart",
        lambda cfg, db, **kwargs: False,
    )
    app = create_app(config)
    with TestClient(app) as client:
        headers = setup_admin(client)
        response = client.post("/admin/api/restart", headers=headers)
        assert response.status_code == 409
        assert "重启中" in response.json()["detail"]



def test_restart_endpoint_refuses_inside_container(config, monkeypatch) -> None:
    monkeypatch.setattr(main_module.restart_module, "in_container", lambda: True)
    app = create_app(config)
    with TestClient(app) as client:
        headers = setup_admin(client)
        response = client.post("/admin/api/restart", headers=headers)
        assert response.status_code == 403



def test_workers_setting_is_not_writable_from_admin(config) -> None:
    app = create_app(config)
    with TestClient(app) as client:
        headers = setup_admin(client)
        response = client.patch(
            "/admin/api/settings",
            headers=headers,
            json={"values": {"workers": 4}},
        )
        assert response.status_code == 400
        assert "settings_not_writable" in response.text
