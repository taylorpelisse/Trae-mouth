"""服务实例自重启：响应返回后由独立辅助进程结束旧实例并重新启动。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import runtime

RESTART_LOCK = "restart"
RESTART_DELAY = 1.5


def server_pid() -> int:
    """当前服务实例的根进程号（多 worker 时是主进程）。"""

    raw = str(os.environ.get("TRAE_MOUTH_MASTER_PID", "") or "").strip()
    if raw:
        try:
            pid = int(raw)
            if pid > 0 and runtime.pid_alive(pid):
                return pid
        except ValueError:
            pass
    return os.getpid()


def in_container() -> bool:
    """容器内退出主进程会直接停掉容器，不能靠辅助进程原地重启。"""

    if os.name == "nt":
        return False
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def request_restart(config: Any, db: Any, *, delay: float = RESTART_DELAY) -> bool:
    """拉起重启辅助进程；已有重启在进行时返回 False。"""

    owner = runtime.owner_id("restart-")
    if not runtime.try_lock(db, RESTART_LOCK, owner, ttl=30.0):
        return False
    try:
        helper = Path(__file__).with_name("restart_helper.py")
        if not helper.is_file():
            raise RuntimeError("restart helper missing")
        log_path = Path(config.data_dir) / "restart.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        command = [
            sys.executable,
            "-I",
            str(helper),
            "--root",
            str(Path(config.root).resolve()),
            "--pid",
            str(server_pid()),
            "--python",
            sys.executable,
            "--log",
            str(log_path),
            "--delay",
            str(delay),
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
            subprocess.Popen(
                command,
                cwd=str(config.root),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                close_fds=True,
                **kwargs,
            )
        return True
    except Exception:
        runtime.release_lock(db, RESTART_LOCK, owner)
        raise
