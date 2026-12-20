from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import sys
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app import update, update_apply
from app.main import VERSION, create_app
from tests.test_api import setup_admin


def test_check_update_max_age_controls_cache(monkeypatch) -> None:
    calls: list[str] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return {
                "tag_name": "v9.9.9",
                "body": "### 新增\n- 条目",
                "html_url": "https://example.com/release",
                "assets": [
                    {"name": "a.zip", "browser_download_url": "https://example.com/a.zip"},
                    {
                        "name": "a.zip.sha256",
                        "browser_download_url": "https://example.com/a.zip.sha256",
                    },
                ],
            }

    class FakeClient:
        def __init__(self, **kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args) -> bool:
            return False

        def get(self, url: str) -> FakeResponse:
            calls.append(url)
            return FakeResponse()

    monkeypatch.setenv("TRAE_MOUTH_UPDATE_REPO", "owner/repo")
    monkeypatch.setattr(update.httpx, "Client", FakeClient)
    monkeypatch.setattr(update, "_cache", {"at": 0.0, "data": None})

    first = update.check_update("0.8.2")
    assert first["latest"] == "v9.9.9"
    assert first["notes"].startswith("### 新增")

    # 默认缓存一小时内不重复请求
    update.check_update("0.8.2")
    assert len(calls) == 1

    # 页面刷新：距上次检查超过最短间隔后重新问 GitHub
    update._cache["at"] -= update.MIN_REFRESH_GAP + 5
    update.check_update("0.8.2", max_age=0)
    assert len(calls) == 2

    # 刚查过就连点刷新，仍走缓存，不消耗 GitHub 额度
    update.check_update("0.8.2", max_age=0)
    assert len(calls) == 2


def test_check_update_disabled_with_explicit_empty_repo(monkeypatch) -> None:
    calls: list[str] = []

    class FakeClient:
        def __init__(self, **kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args) -> bool:
            return False

        def get(self, url: str):
            calls.append(url)
            raise AssertionError("disabled update source must not hit the network")

    # 显式写成空值才表示禁用；变量缺省时走默认仓库
    monkeypatch.setenv("TRAE_MOUTH_UPDATE_REPO", "")
    monkeypatch.setattr(update.httpx, "Client", FakeClient)
    monkeypatch.setattr(update, "_cache", {"at": 0.0, "data": None})

    result = update.check_update("1.0.0", force=True)
    assert result["ok"] is True
    assert result["disabled"] is True
    assert result["latest"] == ""
    assert result["available"] is False
    assert calls == []


def test_check_update_defaults_to_project_repo(monkeypatch) -> None:
    monkeypatch.delenv("TRAE_MOUTH_UPDATE_REPO", raising=False)
    assert update._repo() == update.DEFAULT_REPO
    assert update._releases_url() == (
        f"https://api.github.com/repos/{update.DEFAULT_REPO}/releases/latest"
    )


def test_version_ordering() -> None:
    assert update._version("v0.1.2") > update._version("0.1.1")
    assert update._version("0.1.10") > update._version("0.1.2")
    assert update._version("0.2") == update._version("0.2.0")
    assert update._version("bad") == ()


def test_version_three_part_patches() -> None:
    assert update._version("0.8.5") == (0, 8, 5)
    assert update._version("0.8.6") > update._version("0.8.5")
    assert update._version("1.0.1") > update._version("1.0.0")
    assert update._version("1.1.0") > update._version("1.0.1")
    # 旧的后缀写法不再扩成补丁段
    assert update._version("0.8.5-v2") == update._version("0.8.5")


def test_extract_skips_private_and_unsafe_files(tmp_path) -> None:
    archive = tmp_path / "release.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("app/main.py", "print('ok')")
        handle.writestr("../escape.txt", "bad")
        handle.writestr("data/secret.db", "bad")
        handle.writestr(".env", "bad")
        handle.writestr("tools/workspace/backup.py", "bad")

    destination = tmp_path / "out"
    update._extract(archive, destination)

    assert (destination / "app" / "main.py").read_text("utf-8") == "print('ok')"
    assert not (destination / "escape.txt").exists()
    assert not (destination / "data").exists()
    assert not (destination / ".env").exists()
    assert not (destination / "tools").exists()


def test_download_reports_progress(tmp_path) -> None:
    body = b"x" * (65536 * 3)
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body)))
    seen: list[int] = []

    digest = update._download(client, "http://release/a.zip", tmp_path / "a.zip", seen.append)

    assert digest == hashlib.sha256(body).hexdigest()
    # 下载只占整条进度曲线的 2-60，校验通过后由后续阶段继续推进
    assert seen[-1] == update.DOWNLOAD_END
    assert seen == sorted(seen)


class _ChunkStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks

    def __iter__(self):
        yield from self.chunks


def test_download_without_length_has_no_percentage(tmp_path) -> None:
    stream = _ChunkStream([b"x" * 65536, b"y"])
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream)))
    seen: list[int] = []

    update._download(client, "http://release/a.zip", tmp_path / "a.zip", seen.append)

    assert seen == []


def test_progress_never_regresses(tmp_path) -> None:
    job = {"percent": 40}
    path = tmp_path / "state.json"
    update._progress(job, path, "installing", 20, "回退")
    # 各阶段衔接时不允许把进度条拉回去
    assert job["percent"] == 40
    update._progress(job, path, "installing", 62, "前进")
    assert job["percent"] == 62


def _write_release(tmp_path, version: str = "0.9.9", *, drop: str = "") -> "Path":
    archive = tmp_path / "release.zip"
    entries = {
        "app/main.py": f'VERSION = "{version}"\n',
        "admin-web/dist/index.html": "<html></html>",
    }
    entries.pop(drop, None)
    with zipfile.ZipFile(archive, "w") as handle:
        for name, text in entries.items():
            handle.writestr(name, text)
    return archive


def test_archive_version_reads_release(tmp_path) -> None:
    assert update._archive_version(_write_release(tmp_path)) == "0.9.9"

    with pytest.raises(ValueError, match="app/main.py"):
        update._archive_version(_write_release(tmp_path, drop="app/main.py"))
    with pytest.raises(ValueError, match="admin-web"):
        update._archive_version(
            _write_release(tmp_path, drop="admin-web/dist/index.html")
        )


def test_import_update_rejects_bad_archive(tmp_path) -> None:
    config = SimpleNamespace(data_dir=tmp_path)
    bad = tmp_path / "upload.zip"
    bad.write_bytes(b"not a zip")

    result = update.import_update(config, "0.9.2", bad)

    assert result["ok"] is False
    assert result["error"]
    # 失败后必须释放应用锁，否则后续更新会一直报 already running
    assert update._applying is False


def test_extract_reports_progress(tmp_path) -> None:
    archive = tmp_path / "release.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        for index in range(5):
            handle.writestr(f"app/file{index}.py", "print('ok')")

    seen: list[int] = []
    update._extract(archive, tmp_path / "out", seen.append)

    assert seen == sorted(seen)
    assert seen[-1] == update.EXTRACT_END


def test_reconcile_marks_done_when_version_matches(tmp_path) -> None:
    config = SimpleNamespace(data_dir=tmp_path)
    update._write_job(update._state_path(config), {"target": "v0.2.6", "status": "restarting"})

    result = update.reconcile(config, "0.2.6")

    assert result is not None and result["status"] == "done"
    assert update.read_job(config)["status"] == "done"


def test_reconcile_marks_failed_when_version_unchanged(tmp_path) -> None:
    config = SimpleNamespace(data_dir=tmp_path)
    update._write_job(update._state_path(config), {"target": "v0.2.6", "status": "restarting"})

    result = update.reconcile(config, "0.2.4")

    assert result is not None and result["status"] == "failed"
    assert "版本未变化" in result["error"]


def test_reconcile_ignores_stale_old_process_after_swap(tmp_path) -> None:
    main_py = tmp_path / "app" / "main.py"
    main_py.parent.mkdir(parents=True)
    main_py.write_text('VERSION = "0.2.6"\n', "utf-8")
    config = SimpleNamespace(data_dir=tmp_path, root=tmp_path)
    update._write_job(update._state_path(config), {"target": "v0.2.6", "status": "restarting"})

    # 磁盘已是新版本，退出中的旧进程仍报旧版本号：不能判失败，保持 restarting
    stale = update.reconcile(config, "0.2.4")
    assert stale is not None and stale["status"] == "restarting"
    assert update.read_job(config)["status"] == "restarting"

    done = update.reconcile(config, "0.2.6")
    assert done is not None and done["status"] == "done"


def test_reconcile_marks_failed_when_disk_version_unchanged(tmp_path) -> None:
    main_py = tmp_path / "app" / "main.py"
    main_py.parent.mkdir(parents=True)
    main_py.write_text('VERSION = "0.2.4"\n', "utf-8")
    config = SimpleNamespace(data_dir=tmp_path, root=tmp_path)
    update._write_job(update._state_path(config), {"target": "v0.2.6", "status": "restarting"})

    result = update.reconcile(config, "0.2.4")

    assert result is not None and result["status"] == "failed"
    assert "版本未变化" in result["error"]


def test_reconcile_corrects_stale_failure_after_restart(tmp_path) -> None:
    config = SimpleNamespace(data_dir=tmp_path)
    update._write_job(
        update._state_path(config),
        {
            "target": "v0.2.6",
            "status": "failed",
            "error": "服务重启后版本未变化，请查看 data/update/update.log",
        },
    )

    result = update.reconcile(config, "0.2.6")

    assert result is not None and result["status"] == "done"
    assert update.read_job(config)["status"] == "done"


def test_reconcile_marks_interrupted_download_failed(tmp_path) -> None:
    config = SimpleNamespace(data_dir=tmp_path)
    update._write_job(update._state_path(config), {"target": "v0.2.6", "status": "downloading"})

    result = update.reconcile(config, "0.2.4")

    assert result is not None and result["status"] == "failed"
    assert "被中断" in result["error"]


def test_clear_job_keeps_running_update(tmp_path) -> None:
    config = SimpleNamespace(data_dir=tmp_path)
    path = update._state_path(config)
    update._write_job(path, {"target": "v0.2.6", "status": "installing"})
    update.clear_job(config)
    assert path.exists()

    update._write_job(path, {"target": "v0.2.6", "status": "done"})
    update.clear_job(config)
    assert not path.exists()


def test_finished_job_expires(tmp_path) -> None:
    config = SimpleNamespace(data_dir=tmp_path)
    path = update._state_path(config)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"target": "v0.2.6", "status": "failed", "updated_at": 1}), "utf-8")

    assert update.read_job(config) is None


def test_apply_update_starts_in_background(tmp_path, monkeypatch) -> None:
    config = SimpleNamespace(data_dir=tmp_path)
    monkeypatch.setattr(
        update,
        "check_update",
        lambda current, force=False, scope="all": {
            "available": True,
            "latest": "v9.9.9",
            "notes": "### 新增\n- 新功能",
        },
    )
    entered = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(update, "_run", lambda *args: (entered.set(), release.wait(5)))
    try:
        result = update.apply_update(config, "0.2.4")

        assert entered.wait(5)
        assert result["ok"] and result["started"] and result["latest"] == "v9.9.9"
        assert result["job"]["status"] == "downloading"
        # 更新内容随任务落盘，重启后仍可回看
        assert "新功能" in result["job"]["notes"]
        assert update.read_job(config)["target"] == "v9.9.9"

        again = update.apply_update(config, "0.2.4")
        assert again == {"ok": False, "error": "update already running"}
    finally:
        release.set()
        update._applying = False


def test_apply_script_extends_shared_state(tmp_path) -> None:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"target": "v0.2.6", "status": "installing"}), "utf-8")

    update_apply.write_state(path, percent=55, detail="正在替换 app/")

    data = json.loads(path.read_text("utf-8"))
    assert data["status"] == "installing"
    assert data["percent"] == 55
    assert isinstance(data["updated_at"], int)


def test_prepare_reports_download_failure_in_plain_words(tmp_path, monkeypatch) -> None:
    config = SimpleNamespace(data_dir=tmp_path)
    transport = httpx.MockTransport(lambda request: httpx.Response(404, text="missing"))
    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=transport))
    info = {
        "latest": "v9.9.9",
        "zip_url": "http://release/a.zip",
        "sha_url": "http://release/a.zip.sha256",
    }

    with pytest.raises(ValueError, match="HTTP 404"):
        update._prepare(config, info, {}, update._state_path(config))

    assert not (tmp_path / "update" / "release-v9.9.9.zip").exists()


def test_run_marks_failed_when_installer_exits_early(tmp_path, monkeypatch) -> None:
    config = SimpleNamespace(data_dir=tmp_path, root=tmp_path)
    monkeypatch.setattr(
        update, "_prepare", lambda *args: (tmp_path / "a.zip", tmp_path / "staging")
    )

    class FakeProcess:
        def wait(self, timeout=None) -> int:
            return 3

    monkeypatch.setattr(update, "_launch", lambda *args: FakeProcess())
    job = {"target": "v9.9.9", "status": "downloading"}
    update._applying = True
    try:
        update._run(config, {}, job)

        assert job["status"] == "failed"
        assert "3" in job["error"]
        assert update.read_job(config)["status"] == "failed"
        assert update._applying is False
    finally:
        update._applying = False


def test_apply_script_installs_tree_and_reports_progress(tmp_path, monkeypatch) -> None:
    staging = tmp_path / "staging"
    (staging / "app").mkdir(parents=True)
    (staging / "app" / "main.py").write_text("new", "utf-8")
    (staging / "admin-web" / "dist").mkdir(parents=True)
    (staging / "admin-web" / "dist" / "index.html").write_text("new page", "utf-8")
    (staging / "release-notes").mkdir()
    (staging / "release-notes" / "v9.md").write_text("notes", "utf-8")
    (staging / "data").mkdir()
    (staging / "data" / "secret.db").write_text("x", "utf-8")
    (staging / ".env").write_text("stale", "utf-8")

    root = tmp_path / "root"
    (root / "app").mkdir(parents=True)
    (root / "app" / "main.py").write_text("old", "utf-8")
    (root / ".env").write_text("keep", "utf-8")
    (root / "run.py").write_text(
        "from pathlib import Path; Path('started').write_text('ok', encoding='utf-8')",
        "utf-8",
    )
    state = tmp_path / "state.json"
    state.write_text(
        json.dumps({"target": "v9.9.9", "status": "installing", "percent": 40}),
        "utf-8",
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "apply.py",
            "--root",
            str(root),
            "--staging",
            str(staging),
            "--archive",
            str(tmp_path / "missing.zip"),
            "--pid",
            "0",
            "--log",
            str(tmp_path / "update.log"),
            "--state",
            str(state),
            "--target",
            "v9.9.9",
        ],
    )

    assert update_apply.main() == 0

    assert (root / "app" / "main.py").read_text("utf-8") == "new"
    assert (root / "admin-web" / "dist" / "index.html").read_text("utf-8") == "new page"
    assert (root / "release-notes" / "v9.md").exists()
    assert (root / ".env").read_text("utf-8") == "keep"
    # 安装包里的运行数据不会被带进来；root/data 下只有待确认标记
    assert not (root / "data" / "secret.db").exists()
    assert not staging.exists()
    # 旧文件进了备份，新进程启动成功前保留待确认标记
    marker = json.loads((root / "data" / "update" / "pending.json").read_text("utf-8"))
    assert marker["target"] == "v9.9.9"
    assert marker["started_once"] is False
    backup = Path(marker["backup"])
    assert (backup / "app" / "main.py").read_text("utf-8") == "old"
    assert (backup / "manifest.json").exists()
    data = json.loads(state.read_text("utf-8"))
    assert data["status"] == "restarting"
    # 重启阶段只报到 97，新进程启动时核对版本后才收尾到 100
    assert data["percent"] == update_apply.COPY_END
    # 新进程由脚本拉起
    for _ in range(100):
        if (root / "started").exists():
            break
        time.sleep(0.1)
    assert (root / "started").read_text("utf-8") == "ok"


def test_update_endpoints_track_background_job(config, monkeypatch) -> None:
    release = threading.Event()
    monkeypatch.setattr(
        update,
        "check_update",
        lambda current, force=False, scope="all": {"available": True, "latest": "v9.9.9"},
    )
    monkeypatch.setattr(update, "_run", lambda *args: release.wait(5))
    client = TestClient(create_app(config))
    try:
        with client:
            headers = setup_admin(client)
            status_url = "/admin/api/update/status"
            assert client.get(status_url).json()["job"] is None

            started = client.post("/admin/api/update/apply", headers=headers)

            assert started.status_code == 200, started.text
            assert started.json()["job"]["status"] == "downloading"
            status = client.get(status_url).json()
            assert status["version"] == VERSION
            assert status["job"]["target"] == "v9.9.9"

            # 进行中的更新不能被确认清除
            assert client.delete("/admin/api/update", headers=headers).status_code == 200
            assert client.get(status_url).json()["job"] is not None

            update._write_job(
                update._state_path(config), {**status["job"], "status": "done"}
            )
            assert client.delete("/admin/api/update", headers=headers).status_code == 200
            assert client.get(status_url).json()["job"] is None
    finally:
        release.set()
        update._applying = False


def test_container_mode_blocks_self_update(config) -> None:
    config.disable_self_update = True
    client = TestClient(create_app(config))
    with client:
        headers = setup_admin(client)
        info = client.get("/admin/api/update").json()
        assert info["self_update_disabled"] is True
        assert client.post("/admin/api/update/apply", headers=headers).status_code == 403
        blocked = client.post(
            "/admin/api/update/import",
            headers={**headers, "Content-Type": "application/zip"},
            content=b"PK\x05\x06" + b"\x00" * 18,
        )
        assert blocked.status_code == 403


def test_restart_finishes_update_when_version_matches(config) -> None:
    # 模拟安装脚本结束旧进程前留下的状态：新进程启动时应把它记为完成
    update._write_job(
        update._state_path(config), {"target": f"v{VERSION}", "status": "restarting"}
    )

    with TestClient(create_app(config)) as client:
        setup_admin(client)
        job = client.get("/admin/api/update/status").json()["job"]

    assert job is not None and job["status"] == "done"


def test_restart_reports_update_that_did_not_take_effect(config) -> None:
    update._write_job(
        update._state_path(config), {"target": "v9.9.9", "status": "restarting"}
    )

    with TestClient(create_app(config)) as client:
        setup_admin(client)
        job = client.get("/admin/api/update/status").json()["job"]

    assert job is not None and job["status"] == "failed"
    assert "版本未变化" in job["error"]


def test_online_update_checks_package_version_before_installing(
    tmp_path, monkeypatch
) -> None:
    """安装包里的版本号必须与 Release 标签一致，否则取消更新、不动任何文件。"""

    config = SimpleNamespace(data_dir=tmp_path / "data", root=tmp_path)
    config.data_dir.mkdir()
    # 安装包里的 VERSION 是 0.9.9
    archive = _write_release(tmp_path)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    monkeypatch.setattr(
        update,
        "_download",
        lambda client, url, target, on_progress=None: (
            shutil.copyfile(archive, target),
            digest,
        )[1],
    )
    monkeypatch.setattr(update, "_fetch_checksum", lambda client, url: digest)
    launched: list[object] = []
    monkeypatch.setattr(update, "_extract_into", lambda *args: launched.append("extract"))
    monkeypatch.setattr(update, "_launch", lambda *args: launched.append(args))

    job = {"target": "v1.2.3", "status": "downloading"}
    update._applying = True
    update._run(config, {"latest": "v1.2.3", "zip_url": "x", "sha_url": "y"}, job)

    assert job["status"] == "failed"
    assert "0.9.9" in job["error"] and "v1.2.3" in job["error"]
    assert "未改动任何文件" in job["error"]
    assert launched == []
    assert update._applying is False

    # 版本号一致时正常进入解压和安装，并把目标版本号交给安装脚本
    job = {"target": "v0.9.9", "status": "downloading"}
    update._applying = True
    update._run(config, {"latest": "v0.9.9", "zip_url": "x", "sha_url": "y"}, job)

    assert launched[0] == "extract"
    assert launched[1][-1] == "v0.9.9"


def _stage_failed_update(root: Path, backup: Path, state: Path) -> None:
    """模拟一次已替换文件、但新版本有问题的更新。"""

    shutil.rmtree(root / "app", ignore_errors=True)
    (root / "app").mkdir(parents=True)
    (root / "app" / "main.py").write_text("broken", "utf-8")
    (root / "run.py").write_text("new run", "utf-8")
    shutil.rmtree(backup, ignore_errors=True)
    (backup / "app").mkdir(parents=True)
    (backup / "app" / "main.py").write_text("old", "utf-8")
    (backup / "files").mkdir()
    (backup / "files" / "run.py").write_text("old run", "utf-8")
    (backup / "manifest.json").write_text(
        json.dumps({"dirs": ["app"], "files": [{"path": "run.py", "existed": True}]}),
        "utf-8",
    )
    state.write_text(json.dumps({"status": "restarting"}), "utf-8")
    marker = root / "data" / "update" / "pending.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps(
            {
                "target": "v9.9.9",
                "backup": str(backup),
                "state": str(state),
                "started_once": False,
            }
        ),
        "utf-8",
    )


def test_apply_script_restores_previous_files_when_install_fails(
    tmp_path, monkeypatch
) -> None:
    staging = tmp_path / "staging"
    (staging / "app").mkdir(parents=True)
    (staging / "app" / "main.py").write_text("new", "utf-8")
    (staging / "admin-web" / "dist").mkdir(parents=True)
    (staging / "admin-web" / "dist" / "index.html").write_text("new page", "utf-8")

    root = tmp_path / "root"
    (root / "app").mkdir(parents=True)
    (root / "app" / "main.py").write_text("old", "utf-8")
    (root / "admin-web" / "dist").mkdir(parents=True)
    (root / "admin-web" / "dist" / "index.html").write_text("old page", "utf-8")
    state = tmp_path / "state.json"
    state.write_text(
        json.dumps({"target": "v9.9.9", "status": "installing", "percent": 85}),
        "utf-8",
    )

    real_swap = update_apply.swap_dir
    swaps: list[str] = []

    def flaky_swap(new_dir, target, keep):
        # app/ 替换成功，替换 admin-web/dist 时出错
        swaps.append(target.name)
        if len(swaps) == 2:
            raise OSError("disk error")
        real_swap(new_dir, target, keep)

    monkeypatch.setattr(update_apply, "swap_dir", flaky_swap)
    monkeypatch.setattr(update_apply, "stop_server", lambda pid, log_path: None)
    monkeypatch.setattr(update_apply, "start_server", lambda *args: True)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "apply.py",
            "--root",
            str(root),
            "--staging",
            str(staging),
            "--archive",
            str(tmp_path / "missing.zip"),
            "--pid",
            "0",
            "--log",
            str(tmp_path / "update.log"),
            "--state",
            str(state),
            "--target",
            "v9.9.9",
        ],
    )

    assert update_apply.main() == 1

    # 报失败时文件必须已经还原，不能停在换了一半的状态
    assert (root / "app" / "main.py").read_text("utf-8") == "old"
    assert (root / "admin-web" / "dist" / "index.html").read_text("utf-8") == "old page"
    assert not (root / "data" / "update" / "pending.json").exists()
    data = json.loads(state.read_text("utf-8"))
    assert data["status"] == "failed"
    assert "安装失败" in data["error"]
    assert "rolled back" in (tmp_path / "update.log").read_text("utf-8")


def test_run_guard_rolls_back_when_new_version_is_broken(tmp_path, monkeypatch) -> None:
    import run as run_module

    root = tmp_path
    backup = tmp_path / "backup-test"
    state = tmp_path / "state.json"
    marker = root / "data" / "update" / "pending.json"

    # 新代码加载不了：还原旧文件，并把原因写进更新进度
    _stage_failed_update(root, backup, state)
    monkeypatch.setattr(run_module, "_precheck", lambda root: 1)
    message = run_module.guard_pending_update(root)

    assert "已自动回滚" in message
    assert (root / "app" / "main.py").read_text("utf-8") == "old"
    assert (root / "run.py").read_text("utf-8") == "old run"
    assert not marker.exists()
    job = json.loads(state.read_text("utf-8"))
    assert job["status"] == "failed"
    assert "回滚" in job["error"]

    # 新代码能加载：只记下「已用新代码启动」，等服务启动完成后再确认这次更新
    _stage_failed_update(root, backup, state)
    monkeypatch.setattr(run_module, "_precheck", lambda root: 0)
    assert run_module.guard_pending_update(root) == ""
    assert json.loads(marker.read_text("utf-8"))["started_once"] is True
    assert (root / "app" / "main.py").read_text("utf-8") == "broken"

    # 上一个进程用新代码启动过却没能完成启动：下次启动时回滚
    assert "已自动回滚" in run_module.guard_pending_update(root)
    assert (root / "app" / "main.py").read_text("utf-8") == "old"
    assert not marker.exists()

    # 没有待确认标记时不做任何事
    assert run_module.guard_pending_update(root) == ""


def test_commit_pending_clears_marker_and_keeps_two_backups(tmp_path) -> None:
    config = SimpleNamespace(data_dir=tmp_path / "data", root=tmp_path)
    update_dir = tmp_path / "data" / "update"
    update_dir.mkdir(parents=True)
    for name in (
        "backup-20260101-000000",
        "backup-20260102-000000",
        "backup-20260103-000000",
    ):
        (update_dir / name).mkdir()
    marker = tmp_path / "data" / "update" / "pending.json"
    marker.write_text("{}", "utf-8")

    update.commit_pending(config)

    assert not marker.exists()
    assert sorted(item.name for item in update_dir.glob("backup-*")) == [
        "backup-20260102-000000",
        "backup-20260103-000000",
    ]


def test_commit_pending_skips_when_running_version_is_old(tmp_path) -> None:
    config = SimpleNamespace(data_dir=tmp_path / "data", root=tmp_path)
    update_dir = tmp_path / "data" / "update"
    update_dir.mkdir(parents=True)
    for name in (
        "backup-20260101-000000",
        "backup-20260102-000000",
        "backup-20260103-000000",
    ):
        (update_dir / name).mkdir()
    marker = update_dir / "pending.json"
    marker.write_text(json.dumps({"target": "v0.2.6"}), "utf-8")

    # 还没退干净的旧进程不能提前确认更新，否则新版本起不来自动回滚就失效了
    update.commit_pending(config, "0.2.4")
    assert marker.exists()
    assert len(list(update_dir.glob("backup-*"))) == 3

    update.commit_pending(config, "0.2.6")
    assert not marker.exists()
    assert sorted(item.name for item in update_dir.glob("backup-*")) == [
        "backup-20260102-000000",
        "backup-20260103-000000",
    ]


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_stop_server_lets_in_flight_requests_finish(monkeypatch, tmp_path) -> None:
    sent: list[int] = []
    monkeypatch.setattr(update_apply.os, "kill", lambda pid, sig: sent.append(sig))
    monkeypatch.setattr(update_apply, "_alive", lambda pid: signal.SIGKILL not in sent)
    monkeypatch.setattr(update_apply, "GRACEFUL_STOP_SECONDS", 0.2)

    update_apply.stop_server(4242, tmp_path / "update.log")

    # 先发终止信号并等待；超时才强制结束
    assert sent[0] == signal.SIGTERM
    assert sent[-1] == signal.SIGKILL


def test_systemd_detection_needs_systemd_as_parent(monkeypatch) -> None:
    """只凭 INVOCATION_ID 不能认定由 systemd 托管：CI 构建机也带着这个变量。"""

    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.setattr(update_apply, "_parent_pid", lambda pid: 1)
    assert update_apply._under_systemd(777) is False

    monkeypatch.setenv("INVOCATION_ID", "job-1")
    monkeypatch.setattr(update_apply, "_parent_pid", lambda pid: 4242)
    monkeypatch.setattr(update_apply, "_parent_comm", lambda parent: "Runner.Worker")
    assert update_apply._under_systemd(777) is False

    monkeypatch.setattr(update_apply, "_parent_pid", lambda pid: 1)
    assert update_apply._under_systemd(777) is True

    # 用户级 systemd 服务：父进程是用户级的 systemd 实例，不是 1 号进程
    monkeypatch.setattr(update_apply, "_parent_pid", lambda pid: 4242)
    monkeypatch.setattr(update_apply, "_parent_comm", lambda parent: "systemd")
    assert update_apply._under_systemd(777) is True

    assert update_apply._under_systemd(0) is False


def test_update_scope_only_allows_selected_versions() -> None:
    assert update.in_scope("1.6.1", "1.6.2", "patch")
    assert not update.in_scope("1.6.1", "1.7.0", "patch")
    assert update.in_scope("1.6.1", "1.7.0", "minor")
    assert not update.in_scope("1.6.1", "2.0.0", "minor")
    assert update.in_scope("1.6.1", "2.0.0", "all")
    # 无法识别的范围按「补丁和小版本」处理
    assert update.update_scope("whatever") == "minor"
    assert not update.in_scope("1.6.1", "2.0.0", "")


def _release(tag: str, prerelease: bool = False) -> dict:
    return {
        "tag_name": tag,
        "body": f"notes {tag}",
        "html_url": f"https://example.com/{tag}",
        "draft": False,
        "prerelease": prerelease,
        "assets": [
            {"name": "a.zip", "browser_download_url": f"https://example.com/{tag}.zip"},
            {
                "name": "a.zip.sha256",
                "browser_download_url": f"https://example.com/{tag}.zip.sha256",
            },
        ],
    }


def _fake_github(monkeypatch, latest: dict, releases: list | None = None) -> list[str]:
    calls: list[str] = []

    class FakeResponse:
        def __init__(self, data: Any) -> None:
            self._data = data

        def raise_for_status(self) -> None:
            pass

        def json(self) -> Any:
            return self._data

    class FakeClient:
        def __init__(self, **kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args) -> bool:
            return False

        def get(self, url: str) -> FakeResponse:
            calls.append(url)
            if url.endswith("/releases/latest"):
                return FakeResponse(latest)
            return FakeResponse(releases or [])

    monkeypatch.setenv("TRAE_MOUTH_UPDATE_REPO", "owner/repo")
    monkeypatch.setattr(update.httpx, "Client", FakeClient)
    monkeypatch.setattr(update, "_cache", {"at": 0.0, "data": None})
    return calls


def test_check_update_picks_newest_release_inside_scope(monkeypatch) -> None:
    latest = _release("v2.0.0")
    # 列表故意不按版本号排序，并混进一个预发布版本
    releases = [
        _release("v1.6.2"),
        _release("v2.1.0-rc", prerelease=True),
        _release("v1.7.0"),
        _release("v1.7.1"),
        _release("v1.6.1"),
        latest,
    ]
    calls = _fake_github(monkeypatch, latest, releases)

    minor = update.check_update("1.6.1", force=True, scope="minor")
    assert minor["latest"] == "v1.7.1"
    assert minor["available"] is True
    assert minor["latest_any"] == "v2.0.0"
    assert minor["scope"] == "minor"
    assert minor["zip_url"].endswith("v1.7.1.zip")
    assert minor["notes"] == "notes v1.7.1"
    # 最新版本不在范围内时才去查发布列表
    assert len(calls) == 2
    assert calls[0].endswith("/releases/latest")
    assert calls[1].endswith("/releases?per_page=30")

    patch = update.check_update("1.6.1", force=True, scope="patch")
    assert patch["latest"] == "v1.6.2"
    assert patch["latest_any"] == "v2.0.0"

    everything = update.check_update("1.6.1", force=True, scope="all")
    assert everything["latest"] == "v2.0.0"
    assert everything["scope"] == "all"
    # 不限制范围时和以前一样，只请求最新版本
    assert calls[-1].endswith("/releases/latest")


def test_check_update_reports_when_nothing_is_in_scope(monkeypatch) -> None:
    calls = _fake_github(
        monkeypatch, _release("v2.0.0"), [_release("v2.0.0"), _release("v1.6.1")]
    )
    result = update.check_update("1.6.1", force=True, scope="minor")
    assert result["ok"] is True
    assert result["available"] is False
    assert result["latest"] == ""
    assert result["latest_any"] == "v2.0.0"

    # 范围换了就不能沿用上一次的缓存
    calls.clear()
    update.check_update("1.6.1", scope="minor")
    assert calls == []
    update.check_update("1.6.1", scope="all")
    assert len(calls) == 1
    assert update._cache["data"]["latest"] == "v2.0.0"


def test_apply_update_respects_scope(tmp_path, monkeypatch) -> None:
    config = SimpleNamespace(data_dir=tmp_path)
    seen: dict[str, str] = {}

    def fake_check(current, *, force=False, scope="all"):
        seen["scope"] = scope
        return {
            "available": False,
            "latest": "",
            "latest_any": "v2.0.0",
            "scope": scope,
        }

    monkeypatch.setattr(update, "check_update", fake_check)
    # 前面的用例会把「正在更新」的标记留成真，这里从空闲状态开始
    update._applying = False
    result = update.apply_update(config, "1.6.1", scope="minor")
    assert seen["scope"] == "minor"
    assert result["ok"] is False
    assert result["error"] == "no_update"
    assert result["latest_any"] == "v2.0.0"


def test_auto_update_settings_are_saved(config) -> None:
    import httpx

    app = create_app(
        config,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(500, text="unexpected request")
        ),
    )
    with TestClient(app) as client:
        headers = setup_admin(client)
        patched = client.patch(
            "/admin/api/settings",
            json={"values": {"auto_update": True, "auto_update_scope": "minor"}},
            headers=headers,
        )
        assert patched.status_code == 200, patched.text
        assert config.auto_update is True
        assert config.auto_update_scope == "minor"
        assert app.state.db.get_setting("config:auto_update") == "true"
        assert app.state.db.get_setting("config:auto_update_scope") == '"minor"'

        # 自动更新不升大版本：大版本留给「一键更新」手动确认
        invalid = client.patch(
            "/admin/api/settings",
            json={"values": {"auto_update_scope": "all"}},
            headers=headers,
        )
        assert invalid.status_code == 400
        assert config.auto_update_scope == "minor"


def test_auto_update_waits_until_no_request_is_in_flight(tmp_path, monkeypatch) -> None:
    from app.db import Database

    db = Database(tmp_path / "auto.db")
    db.migrate()
    config = SimpleNamespace(data_dir=tmp_path, auto_update_scope="minor")
    applied: list[str] = []

    monkeypatch.setattr(
        update,
        "check_update",
        lambda current, **kwargs: {"available": True, "latest": "v1.7.0"},
    )
    monkeypatch.setattr(
        update,
        "apply_update",
        lambda config, current, scope="all": applied.append(scope) or {"ok": True},
    )

    # 有请求正在处理：先不更新
    now = int(time.time())
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO account_inflight(account_id, owner_pid, created_at, expires_at) "
            "VALUES ('a1', 1, ?, ?)",
            (now, now + 60),
        )
    assert update.auto_update_once(config, db, "1.6.1")[0] == "postponed"
    assert applied == []

    # 刚收到过请求：也先不更新
    with db.tx() as conn:
        conn.execute("DELETE FROM account_inflight")
    db.set_setting(update.LAST_REQUEST_KEY, json.dumps(time.time() - 10))
    assert update.auto_update_once(config, db, "1.6.1")[0] == "postponed"

    # 安静了足够久才安装，并且只装允许范围内的版本
    db.set_setting(
        update.LAST_REQUEST_KEY,
        json.dumps(time.time() - update.AUTO_UPDATE_IDLE_SECONDS - 5),
    )
    status, idle, latest = update.auto_update_once(config, db, "1.6.1")
    assert (status, latest) == ("started", "v1.7.0")
    assert idle >= update.AUTO_UPDATE_IDLE_SECONDS
    assert applied == ["minor"]


def test_auto_update_runs_only_when_enabled(config) -> None:
    """关闭时后台只检查不安装；范围无法识别时按「仅补丁」处理。"""

    assert config.auto_update is False
    assert config.auto_update_scope == "patch"
    assert update.update_scope("all") == "all"
    assert "all" not in update.AUTO_UPDATE_SCOPES
