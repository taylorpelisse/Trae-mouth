from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

import httpx

# 在线更新默认仓库：未配置该项时指向本项目 Release，开箱即可检查更新
DEFAULT_REPO = "taylorpelisse/Trae-mouth"


def _repo() -> str:
    """更新源仓库；未设置环境变量时用默认仓库，显式留空表示不启用在线更新。"""

    if "TRAE_MOUTH_UPDATE_REPO" in os.environ:
        return os.environ["TRAE_MOUTH_UPDATE_REPO"].strip()
    return DEFAULT_REPO


def _releases_url() -> str:
    repo = _repo()
    if not repo:
        return ""
    return f"https://api.github.com/repos/{repo}/releases/latest"


def _releases_list_url() -> str:
    repo = _repo()
    if not repo:
        return ""
    return f"https://api.github.com/repos/{repo}/releases?per_page=30"


# 一键更新允许的范围：patch 只升补丁版本（1.6.1 → 1.6.2），minor 升到同一大版本
# 内的小版本（→ 1.7.0），all 不限制。大版本默认不自动升：接口或配置可能有不
# 兼容的变化，要由管理员手动确认。
UPDATE_SCOPES = ("patch", "minor", "all")
# 自动更新只升补丁或小版本；大版本要由管理员用「一键更新」手动确认
AUTO_UPDATE_SCOPES = ("patch", "minor")
# 自动更新要等到没有请求在处理时才进行：重启会打断正在处理的请求
AUTO_UPDATE_IDLE_SECONDS = 60
# 最近一次收到请求的时刻，存在设置表里，多个 worker 共用
LAST_REQUEST_KEY = "runtime:last_request_at"
_EMPTY_RELEASE = {
    "latest": "",
    "notes": "",
    "release_url": "",
    "published_at": "",
    "zip_url": "",
    "sha_url": "",
}


# 后台每小时检查一次；页面打开或刷新时额外按需检查
CACHE_TTL = 3600
# 页面触发的检查最短间隔：防止连点刷新把 GitHub 未登录额度（60 次/小时）打满
MIN_REFRESH_GAP = 60
MAX_ZIP_BYTES = 200 * 1024 * 1024
MAX_EXTRACT_BYTES = 300 * 1024 * 1024
MAX_FILE_BYTES = 50 * 1024 * 1024
USER_AGENT = "Trae-Mouth-Updater"

STATE_FILE = "state.json"
VERSION_UNCHANGED_ERROR = "服务重启后版本未变化，请查看 data/update/update.log"
# 已结束的更新记录保留一天，供页面刷新后展示结果
TERMINAL_TTL = 86400
JOB_STATUSES = ("downloading", "installing", "restarting", "done", "failed")
ACTIVE_STATUSES = ("downloading", "installing", "restarting")
# 单一进度曲线：各阶段首尾相接，只增不减，页面只展示这一条进度条。
# 准备 1-2、下载 2-60、校验 60-62、解压 62-85、替换与拷贝 85-97、重启 97-100。
DOWNLOAD_START = 2
DOWNLOAD_END = 60
VERIFY_END = 62
EXTRACT_START = VERIFY_END
EXTRACT_END = 85
DEPLOY_START = EXTRACT_END

_cache_lock = threading.Lock()
_cache: dict[str, Any] = {"at": 0.0, "data": None}
_apply_lock = threading.Lock()
_applying = False

_SKIP_TOP_DIRS = {"data", ".git", "node_modules", "__pycache__", ".pytest_cache"}
_SKIP_EXACT = {".env", "master.key", "admin-password.txt", "trae_mouth.lock"}


# 版本号统一三段式（1.0.0 / 1.0.1），只按数字段比较
_BASE_VERSION = re.compile(r"^(\d+(?:\.\d+)*)")


def _version(value: str) -> tuple[int, ...]:
    text = str(value or "").strip().lstrip("vV")
    match = _BASE_VERSION.match(text)
    if not match:
        return ()
    parts = [int(part) for part in match.group(1).split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def _headers() -> dict[str, str]:
    return {"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT}


def update_scope(value: Any) -> str:
    """允许的更新范围；无法识别的值按「补丁和小版本」处理。"""

    text = str(value or "").strip().lower()
    return text if text in UPDATE_SCOPES else "minor"


def in_scope(current: str, target: str, scope: Any) -> bool:
    """target 是否落在 current 允许更新的范围内。"""

    level = update_scope(scope)
    if level == "all":
        return True
    base, version = _version(current), _version(target)
    if not base or not version:
        return False
    # 补丁：大版本和小版本号都不变；小版本：只有大版本号不变
    kept = 1 if level == "minor" else 2
    return version[:kept] == base[:kept]


def _release_fields(data: Any) -> dict[str, Any]:
    """从一条 Release 记录里取出更新要用的字段。"""

    if not isinstance(data, dict):
        return dict(_EMPTY_RELEASE)
    assets = data.get("assets") if isinstance(data.get("assets"), list) else []
    zip_asset = next(
        (item for item in assets if str(item.get("name", "")).endswith(".zip")),
        None,
    )
    sha_asset = next(
        (
            item
            for item in assets
            if str(item.get("name", "")).endswith(".zip.sha256")
        ),
        None,
    )
    return {
        "latest": str(data.get("tag_name") or "").strip(),
        "notes": str(data.get("body") or "")[:20000],
        "release_url": str(data.get("html_url") or ""),
        "published_at": str(data.get("published_at") or ""),
        "zip_url": str((zip_asset or {}).get("browser_download_url") or ""),
        "sha_url": str((sha_asset or {}).get("browser_download_url") or ""),
    }


def _newest_in_scope(
    client: httpx.Client, current: str, scope: str
) -> dict[str, Any]:
    """发布列表里比 current 新、并且在允许范围内的最新版本。

    列表接口按发布时间排序，不保证版本号从新到旧，所以逐个比较版本号。
    """

    url = _releases_list_url()
    if not url:
        return dict(_EMPTY_RELEASE)
    try:
        response = client.get(url)
        response.raise_for_status()
        items = response.json()
    except Exception:
        return dict(_EMPTY_RELEASE)
    base = _version(current)
    chosen: dict[str, Any] = dict(_EMPTY_RELEASE)
    chosen_version = base
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or item.get("draft") or item.get("prerelease"):
            continue
        tag = str(item.get("tag_name") or "").strip()
        version = _version(tag)
        if version > chosen_version and in_scope(current, tag, scope):
            chosen, chosen_version = _release_fields(item), version
    return chosen


def check_update(
    current: str,
    *,
    force: bool = False,
    max_age: float | None = None,
    scope: str = "all",
) -> dict[str, Any]:
    """查询可更新到的 Release；max_age 可临时缩短缓存时间（页面刷新用）。

    scope 是允许更新的范围：最新版本不在范围内时，改到发布列表里找范围内最新的
    一个。返回的 latest 是范围内可更新到的版本，latest_any 是不分范围的最新版本。
    """

    level = update_scope(scope)
    now = time.monotonic()
    ttl = (
        CACHE_TTL
        if max_age is None
        else max(MIN_REFRESH_GAP, float(max_age))
    )
    with _cache_lock:
        cached = _cache.get("data")
        if (
            not force
            and cached is not None
            and cached.get("scope", "all") == level
            and now - float(_cache["at"]) < ttl
        ):
            return dict(cached)

    result: dict[str, Any] = {
        "ok": False,
        "current": current,
        "latest": "",
        "latest_any": "",
        "available": False,
        "error": "",
        "scope": level,
    }
    url = _releases_url()
    if not url:
        # 显式留空表示不启用在线更新：不请求外网，直接返回“未配置”，
        # 页面据此显示提示而不是“检查失败”。
        result.update({"ok": True, "disabled": True})
        with _cache_lock:
            _cache["data"] = dict(result)
            _cache["at"] = now
        return result
    current_version = _version(current)
    try:
        with httpx.Client(
            timeout=10, follow_redirects=True, headers=_headers()
        ) as client:
            response = client.get(url)
            response.raise_for_status()
            fields = _release_fields(response.json())
            newer = bool(_version(fields["latest"]) > current_version)
            result["latest_any"] = fields["latest"] if newer else ""
            if newer and not in_scope(current, fields["latest"], level):
                fields = _newest_in_scope(client, current, level)
        result.update(fields)
        newer = bool(_version(fields["latest"]) > current_version)
        result["ok"] = True
        result["available"] = bool(newer and fields["zip_url"] and fields["sha_url"])
        if newer and not result["available"]:
            result["error"] = "release assets missing"
    except Exception as exc:
        result["error"] = str(exc)[:300]

    with _cache_lock:
        _cache["at"] = time.monotonic()
        _cache["data"] = result
    return dict(result)


def idle_seconds(db: Any, now: float | None = None) -> float:
    """距离最近一次请求活动过了多少秒；有请求正在处理时返回 0。"""

    moment = time.time() if now is None else float(now)
    try:
        with db.read() as conn:
            row = conn.execute(
                "SELECT MAX(created_at) FROM account_inflight WHERE expires_at > ?",
                (int(moment),),
            ).fetchone()
        if row and row[0]:
            return 0.0
        raw = db.get_setting(LAST_REQUEST_KEY)
    except Exception:
        return 0.0
    try:
        latest = float(json.loads(raw))
    except (TypeError, ValueError):
        latest = 0.0
    return max(0.0, moment - latest)


def auto_update_once(config: Any, db: Any, current: str) -> tuple[str, float, str]:
    """自动更新的一次检查，返回（结果，距最近一次请求活动的秒数，可更新到的版本）。

    结果有四种：none 没有允许范围内的新版本；postponed 有新版本但最近还有请求，
    稍后再试；started 已经开始下载安装；failed 发起失败。
    """

    scope = str(getattr(config, "auto_update_scope", "") or "").strip().lower()
    if scope not in AUTO_UPDATE_SCOPES:
        scope = "patch"
    info = check_update(current, max_age=300, scope=scope)
    if not info.get("available"):
        return "none", 0.0, str(info.get("latest") or "")
    idle = idle_seconds(db)
    if idle < AUTO_UPDATE_IDLE_SECONDS:
        return "postponed", idle, str(info.get("latest") or "")
    result = apply_update(config, current, scope=scope)
    return (
        "started" if result.get("ok") else "failed",
        idle,
        str(info.get("latest") or ""),
    )


# -- progress state ---------------------------------------------------------
# 进度保存在 data/update/state.json，页面刷新或换设备后读到的都是同一份进度。


def _state_path(config: Any) -> Path:
    return Path(config.data_dir) / "update" / STATE_FILE


def _write_job(path: Path, job: dict[str, Any]) -> None:
    job["updated_at"] = int(time.time())
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(job, handle, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        # 进度只用于展示，写失败不影响更新本身
        pass


def _read_job(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("status") not in JOB_STATUSES:
        return None
    if (
        data["status"] not in ACTIVE_STATUSES
        and time.time() - float(data.get("updated_at") or 0) > TERMINAL_TTL
    ):
        return None
    return data


def read_job(config: Any) -> dict[str, Any] | None:
    return _read_job(_state_path(config))


def clear_job(config: Any) -> None:
    """页面确认过结果后清除记录；进行中的更新不能被清除。"""
    path = _state_path(config)
    job = _read_job(path)
    if job and job.get("status") not in ACTIVE_STATUSES:
        try:
            path.unlink()
        except OSError:
            pass


def _disk_version(root: Any) -> str:
    """当前磁盘上 app/main.py 的版本号；读不到返回空串。"""

    if not root:
        return ""
    try:
        text = (Path(root) / "app" / "main.py").read_text("utf-8", "replace")
    except (OSError, TypeError, ValueError):
        return ""
    match = re.search(r'^VERSION\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return match.group(1).strip() if match else ""


def reconcile(config: Any, current: str) -> dict[str, Any] | None:
    """服务启动时核对没走到头的更新：版本到位记为完成，否则记为失败。"""
    path = _state_path(config)
    job = _read_job(path)
    if not job:
        return job
    current_version = _version(current)
    target_version = _version(str(job.get("target") or ""))
    if job.get("status") not in ACTIVE_STATUSES:
        # 更新期间旧进程可能抢到 leader 写下"版本未变化"；新版本启动后版本已到位，改判完成
        if (
            job.get("status") == "failed"
            and current_version >= target_version
            and str(job.get("error") or "").startswith("服务重启后版本未变化")
        ):
            job.update(status="done", percent=100, detail="", error="")
            _write_job(path, job)
        return job
    if current_version >= target_version:
        job.update(status="done", percent=100, detail="", error="")
        _write_job(path, job)
        return job
    # 旧进程在退出窗口里抢到 leader 时也会走到这里，它内存里还是旧版本号，
    # 但磁盘文件已经替换成新版本：不能记失败，留给重启后的新进程核对
    disk_version = _version(_disk_version(getattr(config, "root", "")))
    if disk_version and disk_version >= target_version:
        return job
    job.update(
        status="failed",
        percent=None,
        detail="",
        error=(
            VERSION_UNCHANGED_ERROR
            if job.get("status") == "restarting"
            else "更新过程中服务被中断，请重新更新"
        ),
    )
    _write_job(path, job)
    return job


def _progress(
    job: dict[str, Any],
    path: Path,
    status: str,
    percent: int | None,
    detail: str = "",
) -> None:
    # 进度只增不减：各阶段首尾相接，重试或回退时不能把已经走过的进度拉回去
    if percent is not None:
        last = job.get("percent")
        if isinstance(last, int) and percent < last:
            percent = last
    job.update(status=status, percent=percent, detail=detail)
    _write_job(path, job)


def _fetch_checksum(client: httpx.Client, url: str) -> str:
    response = client.get(url)
    response.raise_for_status()
    match = re.search(r"\b([0-9a-fA-F]{64})\b", response.text)
    return match.group(1).lower() if match else ""


def _download(
    client: httpx.Client,
    url: str,
    target: Path,
    on_progress: Any = None,
) -> str:
    """下载安装包，断点续传最多重试三次。

    网络中断后用 Range 从已下载位置续传；服务端不支持 Range（回 200）时
    从头重下。进度映射到下载阶段，配合 _progress 的单调保护不会回退。
    """

    digest = hashlib.sha256()
    total = 0
    expected = 0
    span = DOWNLOAD_END - DOWNLOAD_START
    for attempt in range(1, 4):
        headers = {"Range": f"bytes={total}-"} if total else {}
        try:
            with client.stream("GET", url, headers=headers) as response:
                if total and response.status_code == 200:
                    # 服务端忽略了 Range，只能从头开始
                    total = 0
                    digest = hashlib.sha256()
                    target.unlink(missing_ok=True)
                response.raise_for_status()
                try:
                    length = int(response.headers.get("content-length", "") or 0)
                except ValueError:
                    length = 0
                if length > 0:
                    expected = total + length
                with target.open("ab" if total else "wb") as handle:
                    for chunk in response.iter_bytes(65536):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > MAX_ZIP_BYTES:
                            raise ValueError("release archive is too large")
                        handle.write(chunk)
                        digest.update(chunk)
                        if on_progress is not None and expected > 0:
                            on_progress(
                                min(
                                    DOWNLOAD_END,
                                    DOWNLOAD_START + span * total // expected,
                                )
                            )
            return digest.hexdigest()
        except ValueError:
            raise
        except (httpx.TransportError, OSError):
            # 连接中断、读超时这类可以续传；HTTP 4xx/5xx 不重试，直接报错
            if attempt >= 3:
                raise
            time.sleep(1.5 * attempt)
    raise ValueError("下载安装包失败，请重试")


def _extract(archive_path: Path, destination: Path, on_progress: Any = None) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    total = 0
    with zipfile.ZipFile(archive_path) as archive:
        entries = [item for item in archive.infolist() if not item.is_dir()]
        for index, item in enumerate(entries, start=1):
            name = item.filename.replace("\\", "/")
            parts = [part for part in name.split("/") if part not in ("", ".")]
            if not parts or any(part == ".." for part in parts):
                continue
            if parts[0] in _SKIP_TOP_DIRS:
                continue
            if name.startswith("tools/workspace/") or name in _SKIP_EXACT:
                continue
            mode = item.external_attr >> 16
            if stat.S_ISLNK(mode):
                continue
            if item.file_size > MAX_FILE_BYTES:
                raise ValueError(f"release file is too large: {name}")
            total += item.file_size
            if total > MAX_EXTRACT_BYTES:
                raise ValueError("release contents are too large")
            target = destination.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(item) as source, target.open("wb") as output:
                shutil.copyfileobj(source, output, 65536)
            if on_progress is not None:
                span = EXTRACT_END - EXTRACT_START
                on_progress(EXTRACT_START + span * index // len(entries))


def _safe_tag(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "").lstrip("vV")) or "latest"


def _extract_into(
    config: Any,
    archive_path: Path,
    job: dict[str, Any],
    path: Path,
    tag: str,
) -> Path:
    staging = Path(config.data_dir) / "update" / f"staging-{tag}"
    if staging.exists():
        shutil.rmtree(staging)
    _progress(job, path, "installing", EXTRACT_START, "正在解压")
    _extract(
        archive_path,
        staging,
        lambda done: _progress(job, path, "installing", done, "正在解压"),
    )
    return staging


def _prepare(
    config: Any,
    info: dict[str, Any],
    job: dict[str, Any],
    path: Path,
) -> tuple[Path, Path]:
    update_dir = Path(config.data_dir) / "update"
    update_dir.mkdir(parents=True, exist_ok=True)
    tag = _safe_tag(str(info["latest"]))
    archive_path = update_dir / f"release-{tag}.zip"
    _progress(job, path, "downloading", DOWNLOAD_START, "正在下载更新包")
    try:
        with httpx.Client(
            timeout=120, follow_redirects=True, headers=_headers()
        ) as client:
            actual = _download(
                client,
                info["zip_url"],
                archive_path,
                lambda done: _progress(job, path, "downloading", done, "正在下载更新包"),
            )
            _progress(job, path, "downloading", DOWNLOAD_END, "正在校验安装包")
            expected = _fetch_checksum(client, info["sha_url"])
    except httpx.HTTPError as exc:
        archive_path.unlink(missing_ok=True)
        status = getattr(getattr(exc, "response", None), "status_code", None)
        raise ValueError(
            f"下载安装包失败（HTTP {status}），请稍后重试"
            if status
            else "连接更新服务器失败，请检查网络后重试"
        ) from exc
    if not expected or actual != expected:
        archive_path.unlink(missing_ok=True)
        raise ValueError("安装包校验失败，请重新更新")
    # 安装前核对安装包里的版本号：对不上说明发布包有问题。此时取消更新，
    # 不会改动任何文件；装完再发现的话，文件已被替换却只能报失败。
    try:
        packaged = _archive_version(archive_path)
    except ValueError as exc:
        archive_path.unlink(missing_ok=True)
        raise ValueError(f"安装包无效，已取消更新：{exc}") from exc
    if _version(packaged) != _version(str(info["latest"])):
        archive_path.unlink(missing_ok=True)
        raise ValueError(
            f"安装包内的版本号 {packaged} 与 Release {info['latest']} 不一致，"
            "已取消更新，未改动任何文件"
        )
    _progress(job, path, "downloading", VERIFY_END, "校验通过")
    staging = _extract_into(config, archive_path, job, path, tag)
    return archive_path, staging


def _server_pid() -> int:
    """需要停止并重启的进程号。

    多 worker 模式下请求由 worker 处理，但服务主进程是启动 run.py 的父进程；
    run.py 会把主进程号写进 TRAE_MOUTH_MASTER_PID。单进程时就是当前进程。
    """

    try:
        return int(os.environ.get("TRAE_MOUTH_MASTER_PID", "") or os.getpid())
    except ValueError:
        return os.getpid()


def _launch(
    config: Any,
    archive_path: Path,
    staging: Path,
    target: str = "",
) -> None:
    updater = Path(config.root) / "app" / "update_apply.py"
    if not updater.exists():
        raise RuntimeError("updater script missing")
    update_dir = Path(config.data_dir) / "update"
    runner = update_dir / "apply.py"
    shutil.copyfile(updater, runner)
    log_path = update_dir / "update.log"
    command = [
        sys.executable,
        "-I",
        str(runner),
        "--root",
        str(config.root),
        "--staging",
        str(staging),
        "--archive",
        str(archive_path),
        "--pid",
        str(_server_pid()),
        "--python",
        sys.executable,
        "--log",
        str(update_dir / "update.log"),
        "--state",
        str(update_dir / STATE_FILE),
        "--target",
        target,
    ]
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.CREATE_NO_WINDOW
        )
    else:
        kwargs["start_new_session"] = True
    with log_path.open("ab", buffering=0) as log:
        return subprocess.Popen(
            command,
            cwd=str(config.root),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            close_fds=True,
            **kwargs,
        )


def _run(config: Any, info: dict[str, Any], job: dict[str, Any]) -> None:
    global _applying
    path = _state_path(config)
    try:
        archive_path, staging = _prepare(config, info, job, path)
        # 先落 85 再拉起安装脚本：脚本自己会接着写到 88-97，顺序反了会盖回去
        _progress(job, path, "installing", DEPLOY_START, "正在替换文件")
        process = _launch(config, archive_path, staging, str(info.get("latest") or ""))
    except Exception as exc:
        job.update(status="failed", percent=None, detail="", error=str(exc)[:300])
        _write_job(path, job)
        _applying = False
        return

    # 安装脚本在本进程仍在服务时替换文件，装完才结束本进程并拉起新进程，
    # 所以安装进度可以一直被页面读到。正常情况下走不到 wait 之后。
    try:
        code: object = process.wait(timeout=600)
    except subprocess.TimeoutExpired:
        code = "超时"
    except Exception:
        return
    job.update(
        status="failed",
        percent=None,
        detail="",
        error=f"安装脚本异常退出（{code}），请重新更新",
    )
    _write_job(path, job)
    _applying = False


def _archive_version(archive_path: Path) -> str:
    """从安装包里读版本号，同时确认这是一份完整的发布包。"""

    with zipfile.ZipFile(archive_path) as archive:
        names = {
            item.filename.replace("\\", "/")
            for item in archive.infolist()
            if not item.is_dir()
        }
        # 只校验发布包必备的两个文件：传错包时直接拒绝，避免把服务目录换空
        if "app/main.py" not in names:
            raise ValueError("安装包里没有 app/main.py，不是有效的更新包")
        if "admin-web/dist/index.html" not in names:
            raise ValueError("安装包里没有 admin-web/dist/index.html，不是有效的更新包")
        text = archive.read("app/main.py").decode("utf-8", "replace")
    match = re.search(r'^VERSION\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not match:
        raise ValueError("安装包里读不到版本号")
    return match.group(1).strip()


def _run_import(
    config: Any,
    archive_path: Path,
    version: str,
    job: dict[str, Any],
) -> None:
    global _applying
    path = _state_path(config)
    try:
        _progress(job, path, "downloading", DOWNLOAD_END, "安装包已上传")
        _progress(job, path, "downloading", VERIFY_END, "校验通过")
        staging = _extract_into(config, archive_path, job, path, _safe_tag(version))
        _progress(job, path, "installing", DEPLOY_START, "正在替换文件")
        process = _launch(config, archive_path, staging, "v" + version.lstrip("vV"))
    except Exception as exc:
        job.update(status="failed", percent=None, detail="", error=str(exc)[:300])
        _write_job(path, job)
        _applying = False
        return
    try:
        code: object = process.wait(timeout=600)
    except subprocess.TimeoutExpired:
        code = "超时"
    except Exception:
        return
    job.update(
        status="failed",
        percent=None,
        detail="",
        error=f"安装脚本异常退出（{code}），请重新更新",
    )
    _write_job(path, job)
    _applying = False


def commit_pending(config: Any, current: str = "") -> None:
    """新版本启动完成后调用：清除待确认标记，只保留最近两份更新备份。

    标记还在的话，下次启动会认为新版本没能启动成功，并按备份回滚。
    current 是调用方进程的版本号；更新时还没退干净的旧进程也会调用这里，
    版本不到目标就跳过，避免提前清掉标记导致新版本启动失败后无法回滚。
    """

    from . import update_apply

    if current:
        try:
            marker = json.loads(
                update_apply.pending_path(Path(config.root)).read_text("utf-8")
            )
        except (OSError, ValueError):
            marker = None
        target = (
            str(marker.get("target") or "") if isinstance(marker, dict) else ""
        )
        if target and _version(current) < _version(target):
            return
    try:
        update_apply.clear_pending(Path(config.root))
    except OSError:
        pass
    backups = sorted((Path(config.data_dir) / "update").glob("backup-*"))
    for stale in backups[:-2]:
        shutil.rmtree(stale, ignore_errors=True)


def import_update(config: Any, current: str, upload: Path) -> dict[str, Any]:
    """用本地导入的 zip 更新；用于服务器连不上 GitHub 时的兜底。"""

    global _applying
    with _apply_lock:
        if _applying:
            return {"ok": False, "error": "update already running"}
        _applying = True

    update_dir = Path(config.data_dir) / "update"
    update_dir.mkdir(parents=True, exist_ok=True)
    archive_path = update_dir / f"import-{uuid.uuid4().hex[:12]}.zip"
    try:
        shutil.move(str(upload), archive_path)
        version = _archive_version(archive_path)
    except Exception as exc:
        archive_path.unlink(missing_ok=True)
        upload.unlink(missing_ok=True)
        _applying = False
        return {"ok": False, "error": str(exc)[:300]}

    job: dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "target": "v" + version.lstrip("vV"),
        "from": current,
        "status": "downloading",
        "percent": DOWNLOAD_END,
        "detail": "",
        "error": "",
        "notes": f"### 新增\n- 本地导入安装包 {version}。",
        "started_at": int(time.time()),
        "updated_at": int(time.time()),
    }
    _write_job(_state_path(config), job)
    threading.Thread(
        target=_run_import,
        args=(config, archive_path, version, job),
        name="trae-mouth-update-import",
        daemon=True,
    ).start()
    return {
        "ok": True,
        "started": True,
        "current": current,
        "latest": job["target"],
        "job": job,
    }


def apply_update(config: Any, current: str, scope: Any = "all") -> dict[str, Any]:
    global _applying
    with _apply_lock:
        if _applying:
            return {"ok": False, "error": "update already running"}
        _applying = True

    try:
        info = check_update(current, force=True, scope=scope)
    except Exception:
        _applying = False
        raise
    if not info.get("available"):
        _applying = False
        return {
            "ok": False,
            "error": info.get("error") or "no_update",
            "current": current,
            "latest": info.get("latest", ""),
            "latest_any": info.get("latest_any", ""),
            "scope": info.get("scope", ""),
        }

    job: dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "target": str(info["latest"]),
        "from": current,
        "status": "downloading",
        "percent": 0,
        "detail": "",
        "error": "",
        # 本次更新内容随进度一起落盘，重启后仍能在页面回看
        "notes": str(info.get("notes") or "")[:20000],
        "started_at": int(time.time()),
        "updated_at": int(time.time()),
    }
    _write_job(_state_path(config), job)
    threading.Thread(
        target=_run, args=(config, info, job), name="trae-mouth-update", daemon=True
    ).start()
    return {
        "ok": True,
        "started": True,
        "current": current,
        "latest": info["latest"],
        "job": job,
    }
