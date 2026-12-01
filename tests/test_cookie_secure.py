from __future__ import annotations

import httpx
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.config import Config
from app.main import _cookie_secure, create_app


def make_request(
    scheme: str,
    *,
    client: tuple[str, int] = ("127.0.0.1", 1234),
    headers: dict[str, str] | None = None,
) -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "scheme": scheme,
        "headers": [
            (name.lower().encode("latin-1"), value.encode("latin-1"))
            for name, value in (headers or {}).items()
        ],
        "client": client,
        "server": ("testserver", 443),
        "query_string": b"",
    }
    return Request(scope)


def make_config(
    config: Config, value: str, trust_proxy: bool = False, db_name: str = "test.db"
) -> Config:
    return Config(
        root=config.root,
        data_dir=config.data_dir,
        db_path=config.data_dir / db_name,
        master_key=config.master_key,
        session_ttl=config.session_ttl,
        prewarm_catalogs=False,
        native_tools=False,
        cookie_secure=value,
        trust_proxy=trust_proxy,
    )


def test_cookie_secure_auto_follows_scheme(config) -> None:
    auto = make_config(config, "auto")
    assert _cookie_secure(make_request("https"), auto) is True
    assert _cookie_secure(make_request("http"), auto) is False


def test_cookie_secure_auto_trusts_forwarded_proto_from_loopback(config) -> None:
    auto = make_config(config, "auto", trust_proxy=True)
    request = make_request("http", headers={"x-forwarded-proto": "https"})
    assert _cookie_secure(request, auto) is True


def test_cookie_secure_auto_ignores_forwarded_proto_from_remote_peer(config) -> None:
    auto = make_config(config, "auto", trust_proxy=True)
    request = make_request(
        "http",
        client=("203.0.113.9", 1234),
        headers={"x-forwarded-proto": "https"},
    )
    assert _cookie_secure(request, auto) is False


def test_cookie_secure_forced_values(config) -> None:
    forced_on = make_config(config, "true")
    forced_off = make_config(config, "false")
    assert _cookie_secure(make_request("http"), forced_on) is True
    assert _cookie_secure(make_request("https"), forced_off) is False


def test_login_cookie_flags_follow_config(config) -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(500, text="upstream disabled in tests")
    )

    for index, (base_url, secure_value, expect_secure) in enumerate(
        (
            ("http://testserver", "auto", False),
            ("https://testserver", "auto", True),
            ("http://testserver", "true", True),
            ("https://testserver", "false", False),
        )
    ):
        scoped = make_config(config, secure_value, db_name=f"case-{index}.db")
        app = create_app(scoped, transport=transport)
        client = TestClient(app, base_url=base_url)
        with client:
            response = client.post(
                "/admin/api/setup",
                json={"username": "admin", "password": "password123"},
            )
            assert response.status_code == 200, response.text
            raw = response.headers.get_list("set-cookie")
            session_cookie = next(item for item in raw if item.startswith("tm_session="))
            assert ("secure" in session_cookie.lower()) is expect_secure, (
                base_url,
                secure_value,
                session_cookie,
            )
