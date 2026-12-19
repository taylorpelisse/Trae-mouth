"""图片/视频生成接口与日志扣费类型筛选。"""

from __future__ import annotations

import json
import struct
import time

import httpx
from fastapi.testclient import TestClient

from app.accounts import importer
from app.main import create_app
from app.media_gen import (
    VIDEO_DURATIONS,
    VIDEO_RESOLUTIONS,
    _mp4_duration_ms,
    image_sign,
)
from app.security import now_ts
from app.upstream import ide_upload
from tests.conftest import auth_payload
from tests.test_api import setup_admin


def _jpeg() -> bytes:
    return b"\xff\xd8\xff\xe0" + b"0" * 200


def _mp4(duration_ms: int = 0) -> bytes:
    ftyp = b"\x00\x00\x00\x0cftypisom"
    if not duration_ms:
        return ftyp + b"0" * 200
    body = b"\x00" * 12 + struct.pack(">I", 1000) + struct.pack(">I", duration_ms)
    body += b"\x00" * 80
    mvhd = struct.pack(">I", len(body) + 8) + b"mvhd" + body
    return ftyp + struct.pack(">I", len(mvhd) + 8) + b"moov" + mvhd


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

        async def fake_video(
            job_id,
            account,
            prompt,
            resolution,
            ratio,
            duration,
            watermark=False,
            image_refs=None,
            video_ref=None,
            api_key_id="",
        ):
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
        assert bodies == [
            {"prompt": "a cat", "image_size": "4096x4096", "watermark": False}
        ]

        media = client.get(f"/admin/api/features/media/{job_id}", headers=headers)
        assert media.status_code == 200
        assert media.content == _jpeg()


def test_image_reference_watermark_and_upload(config, monkeypatch) -> None:
    balances = [100.0, 89.98]
    bodies: list[dict] = []

    async def fake_upload(*args, **kwargs):
        return "ref-image"

    monkeypatch.setattr(ide_upload, "upload_image", fake_upload)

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
                json={"message": "success", "uri": "tos-cn-test/gen_image/ref"},
            )
        if path == "/api/ide/v1/get_resource_url":
            return httpx.Response(
                200,
                json={
                    "url_map": {
                        "tos-cn-test/gen_image/ref": "https://cdn.example/ref.jpg"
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
        media = app.state.media

        uploaded = client.post(
            "/admin/api/features/media/upload?kind=image",
            content=_jpeg(),
            headers={**headers, "Content-Type": "image/jpeg"},
        )
        assert uploaded.status_code == 200, uploaded.text
        reference_id = uploaded.json()["id"]
        assert list(media.uploads.glob(reference_id + "*"))

        created = client.post(
            "/admin/api/features/image-generation",
            json={
                "prompt": "a cat",
                "size": "2048x2048",
                "watermark": True,
                "reference_ids": [reference_id],
            },
            headers=headers,
        )
        assert created.status_code == 200, created.text
        job_id = created.json()["job"]["id"]

        job = _wait_job(client, headers, "image", job_id)
        assert job["status"] == "succeeded", job
        assert job["params"]["watermark"] is True
        assert job["params"]["ref_count"] == 1
        assert job["billing_type"] == "observed"
        assert job["credits"] == 10.02
        assert bodies == [
            {
                "prompt": "a cat",
                "image_size": "2048x2048",
                "watermark": True,
                "image_urls": ["ref-image"],
            }
        ]
        assert not list(media.uploads.glob(reference_id + "*"))


def test_video_reference_watermark_request(config, monkeypatch) -> None:
    balances = [100.0, 28.37]
    bodies: list[dict] = []

    async def fake_upload_image(*args, **kwargs):
        return "ref-image"

    async def fake_upload_video(*args, **kwargs):
        return "ref-video"

    monkeypatch.setattr(ide_upload, "upload_image", fake_upload_image)
    monkeypatch.setattr(ide_upload, "upload_video", fake_upload_video)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/trae/api/v2/pay/ide_user_ent_usage":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"total_balance": balances.pop(0)}},
            )
        if path == "/api/ide/v1/tool_text_to_video_stream":
            bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                text=(
                    'event: result\n'
                    'data: {"uri":"tos-video","last_frame_url":"tos-frame"}\n\n'
                    'event: done\n'
                    'data: {"finish_reason":"stop"}\n\n'
                ),
                headers={"content-type": "text/event-stream"},
            )
        if path == "/api/ide/v1/get_resource_url":
            return httpx.Response(
                200,
                json={
                    "url_map": {
                        "tos-video": "https://cdn.example/video.mp4",
                        "tos-frame": "https://cdn.example/frame.jpg",
                    }
                },
            )
        if request.url.host == "cdn.example":
            if request.url.path.endswith(".mp4"):
                return httpx.Response(
                    200, content=_mp4(), headers={"content-type": "video/mp4"}
                )
            return httpx.Response(
                200, content=_jpeg(), headers={"content-type": "image/jpeg"}
            )
        return httpx.Response(500, text="unexpected")

    app = create_app(config, transport=httpx.MockTransport(handler))
    client = TestClient(app)
    with client:
        headers = setup_admin(client)
        _add_account(app)
        media = app.state.media

        image = client.post(
            "/admin/api/features/media/upload?kind=image",
            content=_jpeg(),
            headers={**headers, "Content-Type": "image/jpeg"},
        ).json()
        video = client.post(
            "/admin/api/features/media/upload?kind=video",
            content=_mp4(5088),
            headers={**headers, "Content-Type": "video/mp4"},
        ).json()

        created = client.post(
            "/admin/api/features/video-generation",
            json={
                "prompt": "a cat walking",
                "resolution": "480p",
                "ratio": "adaptive",
                "duration": 5,
                "watermark": True,
                "reference_image_ids": [image["id"]],
                "reference_video_id": video["id"],
            },
            headers=headers,
        )
        assert created.status_code == 200, created.text
        job_id = created.json()["job"]["id"]

        job = _wait_job(client, headers, "video", job_id)
        assert job["status"] == "succeeded", job
        assert job["params"]["watermark"] is True
        assert job["params"]["ref_count"] == 1
        assert job["params"]["video_ref"] is True
        assert job["billing_type"] == "observed"
        assert job["credits"] == 71.63
        assert bodies == [
            {
                "prompt": "a cat walking",
                "resolution": "480p",
                "ratio": "adaptive",
                "duration": 5,
                "watermark": True,
                "image_urls": ["ref-image"],
                "video_urls": ["ref-video"],
                "total_input_video_duration_ms": 5088,
            }
        ]
        assert not list(media.uploads.glob(image["id"] + "*"))
        assert not list(media.uploads.glob(video["id"] + "*"))


def test_public_image_generation_and_media_ownership(config) -> None:
    balances = [100.0, 90.0]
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
                json={"message": "success", "uri": "tos-cn-test/public/image"},
            )
        if path == "/api/ide/v1/get_resource_url":
            return httpx.Response(
                200,
                json={
                    "url_map": {
                        "tos-cn-test/public/image": "https://cdn.example/public.jpg"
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
        _add_account(app)
        key1, token1 = app.state.api_keys.create(name="media-1")
        _, token2 = app.state.api_keys.create(name="media-2")
        headers1 = {
            "Authorization": f"Bearer {token1}",
            "Idempotency-Key": "public-image-1",
        }
        headers2 = {"Authorization": f"Bearer {token2}"}

        response = client.post(
            "/v1/images/generations",
            json={"prompt": "a cat", "size": "2048x2048", "watermark": True},
            headers=headers1,
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert bodies == [
            {
                "prompt": "a cat",
                "image_size": "2048x2048",
                "watermark": True,
            }
        ]
        media_url = payload["data"][0]["url"]
        job_id = media_url.split("?", 1)[0].rsplit("/", 1)[-1]
        assert app.state.media.store.get(job_id)["api_key_id"] == key1.id
        assert len(bodies) == 1

        repeated = client.post(
            "/v1/images/generations",
            json={"prompt": "a cat", "size": "2048x2048", "watermark": True},
            headers=headers1,
        )
        assert repeated.status_code == 200, repeated.text
        assert repeated.json()["data"][0]["url"].split("?", 1)[0].endswith(
            f"/v1/media/{job_id}"
        )
        assert len(bodies) == 1

        media_path = media_url.replace("http://testserver", "")
        media = client.get(media_path)
        assert media.status_code == 200
        assert media.content == _jpeg()
        assert client.get(f"/v1/media/{job_id}", headers=headers2).status_code == 404


def test_public_video_generation_status(config) -> None:
    balances = [100.0, 28.37]

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/trae/api/v2/pay/ide_user_ent_usage":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"total_balance": balances.pop(0)}},
            )
        if path == "/api/ide/v1/tool_text_to_video_stream":
            return httpx.Response(
                200,
                text=(
                    'event: result\n'
                    'data: {"uri":"tos-video","last_frame_url":"tos-frame"}\n\n'
                    'event: done\n'
                    'data: {"finish_reason":"stop"}\n\n'
                ),
                headers={"content-type": "text/event-stream"},
            )
        if path == "/api/ide/v1/get_resource_url":
            return httpx.Response(
                200,
                json={
                    "url_map": {
                        "tos-video": "https://cdn.example/video.mp4",
                        "tos-frame": "https://cdn.example/frame.jpg",
                    }
                },
            )
        if request.url.host == "cdn.example":
            if request.url.path.endswith(".mp4"):
                return httpx.Response(
                    200, content=_mp4(), headers={"content-type": "video/mp4"}
                )
            return httpx.Response(
                200, content=_jpeg(), headers={"content-type": "image/jpeg"}
            )
        return httpx.Response(500, text="unexpected")

    app = create_app(config, transport=httpx.MockTransport(handler))
    client = TestClient(app)
    with client:
        _add_account(app)
        _, token = app.state.api_keys.create(name="media-video")
        headers = {"Authorization": f"Bearer {token}"}

        created = client.post(
            "/v1/videos/generations",
            json={
                "prompt": "a cat walking",
                "resolution": "480p",
                "ratio": "adaptive",
                "duration": 5,
            },
            headers=headers,
        )
        assert created.status_code == 202, created.text
        job_id = created.json()["id"]
        assert created.json()["status"] in {"queued", "running", "succeeded"}

        deadline = time.time() + 10
        while time.time() < deadline:
            status = client.get(
                f"/v1/videos/generations/{job_id}", headers=headers
            )
            assert status.status_code == 200, status.text
            if status.json()["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.05)
        payload = status.json()
        assert payload["status"] == "succeeded", payload
        assert f"/v1/media/{job_id}?token=" in payload["url"]
        assert "poster_url" in payload

        media_path = payload["url"].replace("http://testserver", "")
        media = client.get(media_path)
        assert media.status_code == 200
        assert media.headers["content-type"].startswith("video/")


def test_standard_image_rejects_watermark_and_references(config) -> None:
    app = create_app(config, transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    client = TestClient(app)
    with client:
        headers = setup_admin(client)
        for body in (
            {"prompt": "a cat", "size": "1024x1024", "watermark": True},
            {
                "prompt": "a cat",
                "size": "1024x1024",
                "reference_ids": ["0" * 32],
            },
        ):
            response = client.post(
                "/admin/api/features/image-generation", json=body, headers=headers
            )
            assert response.status_code == 400
            assert "不支持参考图或水印" in response.json()["detail"]


def test_mp4_duration_parser() -> None:
    assert _mp4_duration_ms(_mp4(5088)) == 5088
    assert _mp4_duration_ms(_mp4()) == 0


def test_admin_cancel_and_retry_media(config) -> None:
    app = create_app(config, transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    client = TestClient(app)
    with client:
        headers = setup_admin(client)
        _add_account(app)
        job = app.state.media.store.create(
            kind="image",
            prompt="a cat",
            params={"size": "1024x1024"},
            account_id="",
        )
        cancelled = client.post(
            f"/admin/api/features/image-generation/{job['id']}/cancel",
            headers=headers,
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["job"]["status"] == "cancelled"

        retried = client.post(
            f"/admin/api/features/image-generation/{job['id']}/retry",
            headers=headers,
        )
        assert retried.status_code == 200, retried.text
        assert retried.json()["job"]["id"] != job["id"]


def test_migrate_old_media_jobs_adds_columns(tmp_path) -> None:
    from app.db import Database

    db = Database(tmp_path / "old.db")
    conn = db.connect()
    conn.execute(
        "CREATE TABLE media_jobs ("
        "id TEXT PRIMARY KEY, kind TEXT NOT NULL, prompt TEXT NOT NULL, "
        "params TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'queued', "
        "progress TEXT NOT NULL DEFAULT '', file_path TEXT NOT NULL DEFAULT '', "
        "poster_path TEXT NOT NULL DEFAULT '', upstream_uri TEXT NOT NULL DEFAULT '', "
        "account_id TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '', "
        "credits REAL NOT NULL DEFAULT 0, billing_type TEXT NOT NULL DEFAULT '', "
        "error TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL, "
        "finished_at INTEGER NOT NULL DEFAULT 0)"
    )
    conn.commit()
    conn.close()

    db.migrate()
    with db.read() as conn:
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(media_jobs)")
        }
        indexes = {
            row["name"] for row in conn.execute("PRAGMA index_list(media_jobs)")
        }
    assert {"api_key_id", "idempotency_key"} <= columns
    assert "idx_media_idempotency" in indexes


def test_media_cleanup_expired(config) -> None:
    app = create_app(config, transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    client = TestClient(app)
    with client:
        job = app.state.media.store.create(
            kind="image",
            prompt="old image",
            params={"size": "1024x1024"},
            account_id="",
        )
        with app.state.db.tx() as conn:
            conn.execute(
                "UPDATE media_jobs SET created_at = ?, status = 'failed' WHERE id = ?",
                (now_ts() - 3 * 86400, job["id"]),
            )
        assert app.state.media.cleanup_expired(1) == 1
        assert app.state.media.store.get(job["id"]) is None


def test_media_history_pagination_search_and_stats(config) -> None:
    app = create_app(config, transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    client = TestClient(app)
    with client:
        headers = setup_admin(client)
        store = app.state.media.store
        for prompt in ("a cat", "a dog", "a cat on a sofa"):
            store.create(
                kind="image",
                prompt=prompt,
                params={"size": "1024x1024"},
                account_id="",
            )

        page1 = client.get(
            "/admin/api/features/image-generation?page=1&page_size=2",
            headers=headers,
        ).json()
        assert page1["total"] == 3
        assert page1["count"] == 2
        page2 = client.get(
            "/admin/api/features/image-generation?page=2&page_size=2",
            headers=headers,
        ).json()
        assert page2["total"] == 3
        assert page2["count"] == 1
        searched = client.get(
            "/admin/api/features/image-generation?q=cat",
            headers=headers,
        ).json()
        assert searched["total"] == 2

        stats = client.get("/admin/api/features/media/stats", headers=headers).json()
        assert stats["image"]["count"] == 3
        assert stats["video"]["count"] == 0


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


def test_high_res_image_prefers_gateway_and_falls_back_on_504(config) -> None:
    balances = [100.0, 80.0]
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/trae/api/v2/pay/ide_user_ent_usage":
            return httpx.Response(
                200, json={"code": 0, "data": {"total_balance": balances.pop(0)}}
            )
        if path == "/api/ide/v1/tool_text_to_image":
            hosts.append(request.url.host)
            # 主网关超时：应自动换到下一个域名
            if request.url.host == "trae-api-cn.mchost.guru":
                return httpx.Response(504, text="gateway timeout")
            return httpx.Response(
                200,
                json={"message": "success", "uri": "tos-cn-test/gen_image/fallback"},
            )
        if path == "/api/ide/v1/get_resource_url":
            return httpx.Response(
                200,
                json={
                    "url_map": {
                        "tos-cn-test/gen_image/fallback": "https://cdn.example/fallback.jpg"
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
        job = _wait_job(client, headers, "image", created.json()["job"]["id"])
        assert job["status"] == "succeeded", job

    # 高清生图先走主网关，504 后回退到独立用量域名
    assert hosts == ["trae-api-cn.mchost.guru", "api5-normal.mchost.guru"]


def test_standard_image_falls_back_to_gateway_on_504(config) -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/ide/v1/text_to_image":
            hosts.append(request.url.host)
            if request.url.host == "api5-normal.mchost.guru":
                return httpx.Response(504, text="gateway timeout")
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
        job = _wait_job(client, headers, "image", created.json()["job"]["id"])
        assert job["status"] == "succeeded", job

    assert hosts == ["api5-normal.mchost.guru", "trae-api-cn.mchost.guru"]


def test_high_res_image_falls_back_on_network_error(config) -> None:
    balances = [100.0, 95.0]
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/trae/api/v2/pay/ide_user_ent_usage":
            return httpx.Response(
                200, json={"code": 0, "data": {"total_balance": balances.pop(0)}}
            )
        if path == "/api/ide/v1/tool_text_to_image":
            hosts.append(request.url.host)
            if request.url.host == "trae-api-cn.mchost.guru":
                raise httpx.ConnectError("connection reset")
            return httpx.Response(
                200,
                json={"message": "success", "uri": "tos-cn-test/gen_image/net"},
            )
        if path == "/api/ide/v1/get_resource_url":
            return httpx.Response(
                200,
                json={
                    "url_map": {
                        "tos-cn-test/gen_image/net": "https://cdn.example/net.jpg"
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
            json={"prompt": "a cat", "size": "2048x2048"},
            headers=headers,
        )
        assert created.status_code == 200, created.text
        job = _wait_job(client, headers, "image", created.json()["job"]["id"])
        assert job["status"] == "succeeded", job

    assert hosts == ["trae-api-cn.mchost.guru", "api5-normal.mchost.guru"]


def test_high_res_image_does_not_regenerate_after_transport_error(config) -> None:
    balances = [100.0, 95.0]
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/trae/api/v2/pay/ide_user_ent_usage":
            return httpx.Response(
                200, json={"code": 0, "data": {"total_balance": balances.pop(0)}}
            )
        if path == "/api/ide/v1/tool_text_to_image":
            calls.append(request.url.host)
            return httpx.Response(
                200,
                json={"message": "success", "uri": "tos-cn-test/gen_image/once"},
            )
        if path == "/api/ide/v1/get_resource_url":
            raise httpx.ReadError("connection dropped")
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
        job = _wait_job(client, headers, "image", created.json()["job"]["id"])
        assert job["status"] == "failed", job

    # 生成成功后的取地址/下载失败不能换域名重新生成，避免重复扣积分
    assert calls == ["trae-api-cn.mchost.guru"]
