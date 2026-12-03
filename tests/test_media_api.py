"""图片/视频生成接口与日志扣费类型筛选。"""

from __future__ import annotations

import json
import time

import httpx
from fastapi.testclient import TestClient

from app.accounts import importer
from app.main import create_app
from app.media_gen import VIDEO_DURATIONS, VIDEO_RESOLUTIONS, image_sign
from app.security import now_ts
from tests.conftest import auth_payload
from tests.test_api import setup_admin


def _jpeg() -> bytes:
    return b"\xff\xd8\xff\xe0" + b"0" * 200


def _mp4() -> bytes:
    return b"\x00\x00\x00\x20ftypisom" + b"0" * 200


def _add_account(app) -> None:
    _, storage = auth_payload()
    record, _ = app.state.accounts.add_imported(importer.import_from_storage(storage))
    assert record.status == "active"


def _wait_job(client: TestClient, headers: dict[str, str], kind: str, job_id: str) -> dict:
    deadline = time.time() + 10
    while time.time() < deadline:
        data = client.get(f"/admin/api/features/{kind}-generation", headers=headers).json()
        job = next((item for item in data["items"] if item["id"] == job_id), None)
        if job and job["status"] in {"succeeded", "failed"}:
            return job
        time.sleep(0.05)
    raise AssertionError(f"{kind} job did not finish")


def test_image_sign_matches_client_algorithm() -> None:
    assert image_sign("A Cat", "1024x1024") == (
        __import__("hashlib")
        .md5(b"a cat" + b"1024x1024" + b"D39&a9..f0+c2-b5e.@")
        .hexdigest()
    )


def test_image_generation_api_and_billing_filter(config) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/ide/v1/text_to_image":
            return httpx.Response(
                200, content=_jpeg(), headers={"content-type": "image/jpeg"}
            )
        return httpx.Response(500, text="unexpected")

    app = create_app(config, transport=httpx.MockTransport(handler))
    client = TestClient(app)
    with client:
        headers = setup_admin(client)
        _add_account(app)

        created = client.post(
            "/admin/api/features/image-generation",
            json={"prompt": "a cat", "size": "1024x1024"},
            headers=headers,
        )
        assert created.status_code == 200, created.text
        job_id = created.json()["job"]["id"]

        job = _wait_job(client, headers, "image", job_id)
        assert job["status"] == "succeeded", job
        assert job["billing_type"] == "unmetered"
        assert job["credits"] == 0
        assert job["file_url"].endswith(f"/features/media/{job_id}")

        media = client.get(f"/admin/api/features/media/{job_id}", headers=headers)
        assert media.status_code == 200
        assert media.headers["content-type"].startswith("image/")
        assert media.content == _jpeg()

        logs = client.get(
            "/admin/api/logs?billing_type=unmetered&request_id=" + job_id,
            headers=headers,
        ).json()
        assert logs["total"] == 1
        assert logs["items"][0]["billing_type"] == "unmetered"
        assert logs["items"][0]["charge_type"] == "image"

        charge_logs = client.get(
            "/admin/api/logs?charge_type=image&request_id=" + job_id,
            headers=headers,
        ).json()
        assert charge_logs["total"] == 1
        assert charge_logs["items"][0]["charge_type"] == "image"
        text_logs = client.get(
            "/admin/api/logs?charge_type=text&request_id=" + job_id,
            headers=headers,
        ).json()
        assert text_logs["total"] == 0

        deleted = client.delete(
            f"/admin/api/features/image-generation/{job_id}", headers=headers
        )
        assert deleted.status_code == 200
        assert (
            client.get(f"/admin/api/features/media/{job_id}", headers=headers).status_code
            == 404
        )


def test_video_generation_api_records_observed_credit(config) -> None:
    app = create_app(config, transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    client = TestClient(app)
    with client:
        headers = setup_admin(client)
        _add_account(app)
        media = app.state.media

        async def fake_video(job_id, account, prompt, resolution, ratio, duration):
            folder = media.root / "videos"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{job_id}.mp4"
            path.write_bytes(_mp4())
            media.store.update(
                job_id,
                status="succeeded",
                file_path=str(path),
                credits=161.18,
                billing_type="observed",
                finished_at=now_ts(),
            )
            media.api_keys.add_event(
                request_id=job_id,
                account_id=account.id,
                model="doubao-seedance-2-0-mini",
                endpoint="/v1/videos/generations",
                status=200,
                credits=161.18,
                billing_ok=True,
                billing_type="observed",
            )
            media._busy.discard(account.id)

        media._run_video = fake_video  # type: ignore[method-assign]

        created = client.post(
            "/admin/api/features/video-generation",
            json={
                "prompt": "a cat walking",
                "resolution": "720p",
                "ratio": "adaptive",
                "duration": 5,
            },
            headers=headers,
        )
        assert created.status_code == 200, created.text
        job_id = created.json()["job"]["id"]

        job = _wait_job(client, headers, "video", job_id)
        assert job["status"] == "succeeded", job
        assert job["billing_type"] == "observed"
        assert job["credits"] == 161.18

        media_resp = client.get(f"/admin/api/features/media/{job_id}", headers=headers)
        assert media_resp.status_code == 200
        assert media_resp.headers["content-type"].startswith("video/")

        logs = client.get(
            "/admin/api/logs?billing_type=observed&request_id=" + job_id,
            headers=headers,
        ).json()
        assert logs["total"] == 1
        assert logs["items"][0]["billing_type"] == "observed"
        assert logs["items"][0]["credits"] == 161.18
        assert logs["items"][0]["charge_type"] == "video"

        charge_logs = client.get(
            "/admin/api/logs?charge_type=video&request_id=" + job_id,
            headers=headers,
        ).json()
        assert charge_logs["total"] == 1
        assert charge_logs["items"][0]["charge_type"] == "video"


def test_high_res_image_uses_tool_endpoint_and_observed_billing(config) -> None:
    balances = [100.0, 79.98]
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/trae/api/v2/pay/ide_user_ent_usage":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"total_balance": balances.pop(0)}},
            )
        if path == "/api/ide/v1/tool_text_to_image":
            bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={"message": "success", "uri": "tos-cn-test/gen_image/4k"},
            )
        if path == "/api/ide/v1/get_resource_url":
            return httpx.Response(
                200,
                json={
                    "url_map": {
                        "tos-cn-test/gen_image/4k": "https://cdn.example/4k.jpg"
                    }
                },
            )
        if request.url.host == "cdn.example":
            return httpx.Response(
                200, content=_jpeg(), headers={"content-type": "image/jpeg"}
            )
        return httpx.Response(500, text="unexpected")

    app = create_app(config, transport=httpx.MockTransport(handler))
    client = TestClient(app)
    with client:
        headers = setup_admin(client)
        _add_account(app)

        created = client.post(
            "/admin/api/features/image-generation",
            json={"prompt": "a cat", "size": "4096x4096"},
            headers=headers,
        )
        assert created.status_code == 200, created.text
        job_id = created.json()["job"]["id"]

        job = _wait_job(client, headers, "image", job_id)
        assert job["status"] == "succeeded", job
        assert job["billing_type"] == "observed"
        assert job["credits"] == 20.02
        assert job["params"]["size"] == "4096x4096"
        assert bodies == [{"prompt": "a cat", "image_size": "4096x4096"}]

        media = client.get(f"/admin/api/features/media/{job_id}", headers=headers)
        assert media.status_code == 200
        assert media.content == _jpeg()


def test_video_duration_and_resolution_options() -> None:
    assert VIDEO_DURATIONS == (5, 10, 15, 20)
    assert VIDEO_RESOLUTIONS == ("480p", "720p")


def test_image_generation_follows_redirect(config) -> None:
    """上游 301 时不能直接当失败；这是 1.1.0 图片生成报 HTTP 301 的根因。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/ide/v1/text_to_image":
            return httpx.Response(500, text="unexpected")
        if request.url.params.get("redirected") != "1":
            return httpx.Response(
                301,
                headers={
                    "Location": "https://api5-normal.mchost.guru/api/ide/v1/text_to_image?redirected=1"
                },
            )
        return httpx.Response(
            200, content=_jpeg(), headers={"content-type": "image/jpeg"}
        )

    app = create_app(config, transport=httpx.MockTransport(handler))
    client = TestClient(app)
    with client:
        headers = setup_admin(client)
        _add_account(app)
        created = client.post(
            "/admin/api/features/image-generation",
            json={"prompt": "a cat", "size": "1024x1024"},
            headers=headers,
        )
        assert created.status_code == 200, created.text
        job = _wait_job(client, headers, "image", created.json()["job"]["id"])
        assert job["status"] == "succeeded", job
