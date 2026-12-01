"""拥堵探针的三个管理接口，按前端实际发送的请求走一遍完整应用（含中间件）。

1.0.1 曾因请求体模型定义在函数内部而全部 422，又因手动探测接口是同步函数而 500；
当时只测了探针逻辑，没有测接口，所以没拦住。
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import create_app
from tests.test_api import setup_admin


def test_model_health_endpoints_accept_frontend_payloads(config) -> None:
    client = TestClient(create_app(config))
    with client:
        headers = setup_admin(client)
        calls = (
            ("GET", "/admin/api/model-health", None, 200),
            ("POST", "/admin/api/model-health", {"enabled": True}, 200),
            ("POST", "/admin/api/model-health", {"models": ["Model-X"]}, 200),
            ("POST", "/admin/api/model-health/run", {}, 200),
            ("GET", "/admin/api/model-health", None, 200),
            ("POST", "/admin/api/model-health", {"enabled": False}, 200),
        )
        for method, path, payload, expected in calls:
            kwargs = {"headers": headers}
            if payload is not None:
                kwargs["json"] = payload
            response = client.request(method, path, **kwargs)
            assert response.status_code == expected, response.text

        state = client.get("/admin/api/model-health", headers=headers).json()
        assert state["enabled"] is False
        assert [item.lower() for item in state["models"]] == ["model-x"]
