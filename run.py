from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

_WORKSPACE_CACHE = Path(__file__).resolve().parent.parent / "cache"
if _WORKSPACE_CACHE.exists():
    _PYCACHE = _WORKSPACE_CACHE / "pycache"
    _PYCACHE.mkdir(parents=True, exist_ok=True)
    sys.pycache_prefix = str(_PYCACHE)

import uvicorn


def _pending_path(root: Path) -> Path:
    # 与 app/update_apply.py 约定的固定位置：这里还不能读配置，找不到自定义数据目录
    return root / "data" / "update" / "pending.json"


def _precheck(root: Path) -> int:
    """新代码能否正常加载；在子进程里试，失败不会影响当前进程。"""

    try:
        result = subprocess.run(
            [sys.executable, "-c", "import app.main"],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=180,
        )
    except (OSError, subprocess.SubprocessError):
        return -1
    return int(result.returncode)


def _restore(root: Path, backup: Path) -> None:
    """按备份目录里的清单，把被替换的目录和被覆盖的文件还原到更新前。"""

    manifest_path = backup / "manifest.json"
    if not manifest_path.is_file():
        return
    manifest = json.loads(manifest_path.read_text("utf-8"))
    for item in reversed(manifest.get("files") or []):
        relative = str(item.get("path") or "")
        target = root / relative
        keep = backup / "files" / relative
        if item.get("existed") and keep.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(keep, target)
        elif not item.get("existed"):
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
    for name in reversed(manifest.get("dirs") or []):
        keep = backup / name
        if not keep.exists():
            continue
        current = root / name
        if current.exists():
            shutil.rmtree(current)
        current.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(keep, current)
        except OSError:
            # 备份目录和程序目录不在同一个磁盘时，改名会失败，改用复制
            shutil.move(str(keep), str(current))


def _report(marker: dict, message: str) -> None:
    """把回滚结果写进更新进度，管理台据此显示原因。"""

    state = str(marker.get("state") or "")
    if not state:
        return
    try:
        path = Path(state)
        data = json.loads(path.read_text("utf-8")) if path.exists() else {}
        if isinstance(data, dict):
            data.update(
                status="failed",
                percent=None,
                detail="",
                error=message,
                updated_at=int(time.time()),
            )
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except (OSError, ValueError):
        pass


def guard_pending_update(root: Path) -> str:
    """确认上一次更新是否已被新版本接管，没有就回滚。

    安装脚本替换文件后会留下待确认标记。新代码加载不了，或者上一个进程
    用新代码启动后没能走到启动完成，都按备份还原到更新前的版本。
    返回值是给管理台看的说明，空串表示无需处理。
    """

    marker_path = _pending_path(root)
    if not marker_path.is_file():
        return ""
    try:
        marker = json.loads(marker_path.read_text("utf-8"))
    except (OSError, ValueError):
        marker = None
    backup = Path(str((marker or {}).get("backup") or ""))
    if not isinstance(marker, dict) or not marker.get("backup") or not backup.is_dir():
        try:
            marker_path.unlink(missing_ok=True)
        except OSError:
            pass
        return ""
    reason = ""
    if marker.get("started_once"):
        reason = "新版本启动失败"
    elif _precheck(root) != 0:
        reason = "新版本代码无法加载"
    else:
        # 记下「已经用新代码启动过」；启动完成后由服务清除标记
        marker["started_once"] = True
        marker_path.write_text(json.dumps(marker, ensure_ascii=False), encoding="utf-8")
        return ""
    try:
        _restore(root, backup)
        message = f"{reason}，已自动回滚到更新前的版本"
    except Exception as exc:  # noqa: BLE001
        message = f"{reason}，自动回滚未完成：{str(exc)[:160]}"
    try:
        marker_path.unlink(missing_ok=True)
    except OSError:
        pass
    _report(marker, message)
    print(f"[update] {message}", file=sys.stderr, flush=True)
    return message


def main() -> None:
    root = Path(__file__).resolve().parent
    try:
        guard_pending_update(root)
    except Exception as exc:  # noqa: BLE001
        # 守护逻辑自身出错不能挡住服务启动
        print(f"[update] 检查上次更新时出错：{exc}", file=sys.stderr, flush=True)

    # 必须在回滚检查之后再导入：回滚后加载的才是还原出来的旧代码
    from app.config import Config
    from app import runtime

    config = Config.load()
    # 每次启动生成新的实例标识，供管理台判断重启是否完成
    os.environ["TRAE_MOUTH_BOOT_ID"] = uuid.uuid4().hex
    os.environ["TRAE_MOUTH_MASTER_PID"] = str(os.getpid())
    os.environ.pop("TRAE_MOUTH_MULTI_WORKER", None)
    workers = max(1, int(getattr(config, "workers", 1) or 1))
    if workers > 1:
        # 多 worker：主进程持有单实例锁，worker 由 uvicorn 拉起并共享端口与数据库
        try:
            lock_fd = runtime.acquire_instance_lock(
                config.data_dir / "trae_mouth.lock"
            )
        except RuntimeError as exc:
            print(f"[startup] {exc}", file=sys.stderr, flush=True)
            raise SystemExit(1) from exc
        from app.db import Database
        from app.media_gen import MediaStore

        db = Database(config.db_path)
        db.migrate()
        try:
            MediaStore(db).fail_stale()
        except Exception:
            pass
        os.environ["TRAE_MOUTH_MULTI_WORKER"] = "1"
        try:
            uvicorn.run(
                "app.main:create_app",
                factory=True,
                host=config.host,
                port=config.port,
                log_level=config.log_level.lower(),
                access_log=False,
                workers=workers,
                timeout_graceful_shutdown=30,
            )
        finally:
            runtime.release_instance_lock(lock_fd)
        return

    from app.main import create_app

    app = create_app(config)
    uvicorn.run(
        app,
        host=config.host,
        port=config.port,
        log_level=config.log_level.lower(),
        access_log=False,
        timeout_graceful_shutdown=30,
    )


if __name__ == "__main__":
    main()
