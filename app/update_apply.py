from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

SKIP_TOP = {"data", ".git", "node_modules", "__pycache__", ".pytest_cache"}
SKIP_NAMES = {".env", "master.key", "admin-password.txt", "trae_mouth.lock"}
# 拷贝其余文件占 90-97，接在解压（62-85）和两次目录替换（85-90）之后，
# 重启后由新进程的版本核对收尾到 100
COPY_START = 90
COPY_END = 97
# 待确认标记的文件名。固定放在 root/data/update 下：启动入口在读取配置之前
# 就要能找到它，所以不跟随自定义的数据目录
PENDING_FILE = "pending.json"
# 重启前给在途请求留出的收尾时间；超过后再强制结束
GRACEFUL_STOP_SECONDS = 30


def log(log_path: Path, message: str) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except OSError:
        pass


def write_state(path: Path, **changes: Any) -> None:
    # 与 app/update.py 共用同一份进度文件；脚本独立运行，不引用 app 包
    try:
        data = json.loads(path.read_text("utf-8")) if path.exists() else {}
        if not isinstance(data, dict):
            return
        data.update(changes, updated_at=int(time.time()))
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, ValueError):
        pass


def pending_path(root: Path) -> Path:
    return root / "data" / "update" / PENDING_FILE


def write_pending(root: Path, data: dict[str, Any]) -> None:
    path = pending_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def clear_pending(root: Path) -> None:
    try:
        pending_path(root).unlink(missing_ok=True)
    except OSError:
        pass


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def wait_for_exit(pid: int, timeout: float = 90.0) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            import ctypes

            synchronize = 0x00100000
            handle = ctypes.windll.kernel32.OpenProcess(synchronize, False, pid)
            if handle:
                ctypes.windll.kernel32.WaitForSingleObject(
                    handle, int(timeout * 1000)
                )
                ctypes.windll.kernel32.CloseHandle(handle)
                return
            time.sleep(3)
            return
        except Exception:
            time.sleep(3)
            return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _alive(pid):
            return
        time.sleep(0.2)


def stop_server(pid: int, log_path: Path) -> None:
    """更新期间旧进程继续提供服务，装完才结束它。

    类 Unix 系统先发终止信号让服务把在途请求处理完，超时才强制结束；
    Windows 没有对应的信号，只能直接结束进程。
    """

    if pid <= 0:
        return
    if os.name == "nt":
        # /T 连同 worker 子进程一起结束，避免多 worker 时残留进程占着端口
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError as exc:
                log(log_path, f"stop pid={pid} failed: {exc}")
        wait_for_exit(pid)
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as exc:
        log(log_path, f"stop pid={pid} failed: {exc}")
    deadline = time.monotonic() + GRACEFUL_STOP_SECONDS
    while time.monotonic() < deadline and _alive(pid):
        time.sleep(0.2)
    if _alive(pid):
        log(log_path, f"pid={pid} did not exit in {GRACEFUL_STOP_SECONDS}s; killing")
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError as exc:
            log(log_path, f"kill pid={pid} failed: {exc}")
    wait_for_exit(pid)


def _move(source: Path, target: Path) -> None:
    # 同一文件系统上改名是原子的；跨文件系统时退回复制
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        shutil.rmtree(target, ignore_errors=True) if target.is_dir() else target.unlink(missing_ok=True)
    try:
        os.replace(source, target)
    except OSError:
        shutil.move(str(source), str(target))


def swap_dir(new_dir: Path, target: Path, keep: Path) -> None:
    """用新目录替换目标目录。旧目录整体挪进 keep 保存，回滚时原样挪回。"""

    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        _move(target, keep)
    try:
        os.replace(new_dir, target)
    except Exception:
        if keep.exists() and not target.exists():
            _move(keep, target)
        raise


def copy_file(source: Path, target: Path, log_path: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    last_error: Exception | None = None
    for _ in range(3):
        try:
            shutil.copy2(source, target)
            return
        except Exception as exc:
            last_error = exc
            time.sleep(0.5)
    raise RuntimeError(f"copy failed: {source} -> {target}: {last_error}")


def _write_manifest(backup: Path, manifest: dict[str, Any]) -> None:
    backup.mkdir(parents=True, exist_ok=True)
    (backup / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )


def apply_tree(
    staging: Path,
    root: Path,
    log_path: Path,
    progress: Callable[[int, str], None],
    backup: Path,
) -> None:
    """替换目录并拷贝其余文件。

    每一步都记进备份目录里的 manifest：哪个目录被整体替换、哪个文件被覆盖、
    被覆盖的文件原来是否存在。替换途中出错时按这份清单原样还原。
    """

    manifest: dict[str, Any] = {"dirs": [], "files": []}
    app_new = staging / "app"
    if app_new.is_dir():
        progress(85, "正在备份并替换 app/")
        swap_dir(app_new, root / "app", backup / "app")
        manifest["dirs"].append("app")
        _write_manifest(backup, manifest)
        log(log_path, "swapped app/")

    dist_new = staging / "admin-web" / "dist"
    if dist_new.is_dir():
        progress(88, "正在备份并替换 admin-web/dist/")
        swap_dir(dist_new, root / "admin-web" / "dist", backup / "admin-web" / "dist")
        manifest["dirs"].append("admin-web/dist")
        _write_manifest(backup, manifest)
        log(log_path, "swapped admin-web/dist/")

    files: list[tuple[Path, Path]] = []
    for source in staging.rglob("*"):
        if not source.is_file():
            continue
        relative = source.relative_to(staging)
        parts = relative.parts
        if not parts or parts[0] in SKIP_TOP or parts[0] == "app":
            continue
        if parts[:2] == ("admin-web", "dist"):
            continue
        if parts[:2] == ("tools", "workspace"):
            continue
        if source.name in SKIP_NAMES:
            continue
        files.append((source, root / relative))
    for index, (source, target) in enumerate(files, start=1):
        relative = target.relative_to(root)
        existed = target.exists()
        if existed:
            keep = backup / "files" / relative
            keep.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, keep)
        copy_file(source, target, log_path)
        manifest["files"].append({"path": relative.as_posix(), "existed": existed})
        _write_manifest(backup, manifest)
        span = COPY_END - COPY_START
        progress(COPY_START + span * index // max(len(files), 1), "正在拷贝文件")
    log(log_path, "copied remaining files")


def restore_tree(root: Path, backup: Path, log_path: Path) -> None:
    """按 manifest 把被替换的目录和被覆盖的文件还原到更新前。"""

    manifest_path = backup / "manifest.json"
    if not manifest_path.exists():
        return
    manifest = json.loads(manifest_path.read_text("utf-8"))
    for item in reversed(manifest.get("files") or []):
        target = root / str(item.get("path") or "")
        keep = backup / "files" / str(item.get("path") or "")
        if item.get("existed") and keep.exists():
            copy_file(keep, target, log_path)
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
        _move(keep, current)
    log(log_path, f"restored files from {backup.name}")


def _parent_pid(pid: int) -> int:
    """父进程号；读不到时返回 -1。"""

    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return -1
    try:
        # 进程名里可能有空格和括号，从最后一个右括号之后开始解析
        return int(stat[stat.rfind(")") + 2 :].split()[1])
    except (ValueError, IndexError):
        return -1


def _parent_comm(parent: int) -> str:
    try:
        return Path(f"/proc/{parent}/comm").read_text().strip()
    except OSError:
        return ""


def _under_systemd(pid: int) -> bool:
    """服务进程是否由 systemd 直接托管。

    托管时主进程退出后 systemd 会清理整个进程组并自动重启服务，安装脚本
    不必、也不能自己拉起新进程。只看 INVOCATION_ID 不够：从 systemd 服务里
    派生出来的进程（例如 CI 构建机）也带着这个变量，所以还要确认父进程就是
    systemd：系统级服务的父进程是 1 号进程，用户级服务的父进程是用户级的
    systemd 实例。
    """

    if pid <= 0 or not os.environ.get("INVOCATION_ID"):
        return False
    parent = _parent_pid(pid)
    if parent <= 0:
        return False
    return parent == 1 or _parent_comm(parent) == "systemd"


def managed_by_systemd(pid: int) -> bool:
    if os.name == "nt" or not Path("/run/systemd/system").is_dir():
        return False
    return _under_systemd(pid)


def start_server(root: Path, python: str, log_path: Path, pid: int = 0) -> bool:
    """拉起新进程；由 systemd 托管时交给 systemd 重启，这里不再另起进程。"""

    if managed_by_systemd(pid):
        log(log_path, "restart left to systemd")
        return True
    kwargs: dict[str, object] = {}
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.CREATE_NO_WINDOW
        )
    else:
        kwargs["start_new_session"] = True
    with log_path.open("ab", buffering=0) as handle:
        subprocess.Popen(
            [python, "run.py"],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=handle,
            close_fds=True,
            **kwargs,
        )
    log(log_path, "server restarted")
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--staging", required=True)
    parser.add_argument("--archive", required=True)
    parser.add_argument("--pid", type=int, default=0)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--log", default="")
    parser.add_argument("--state", default="")
    parser.add_argument("--target", default="")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    staging = Path(args.staging).resolve()
    archive = Path(args.archive)
    log_path = (
        Path(args.log)
        if args.log
        else root / "data" / "update" / "update.log"
    )
    state_path = Path(args.state) if args.state else None
    update_dir = state_path.parent if state_path is not None else root / "data" / "update"
    backup = update_dir / f"backup-{time.strftime('%Y%m%d-%H%M%S')}"

    def progress(percent: int, detail: str = "", status: str = "installing") -> None:
        if state_path is not None:
            write_state(
                state_path, status=status, percent=percent, detail=detail, error=""
            )

    log(log_path, f"updater started pid={args.pid} root={root}")
    # 待确认标记：新进程启动成功后删除；启动失败则由启动入口按备份回滚。
    # 标记写不进去不影响更新本身，只是失去了启动失败后自动回滚的保护。
    try:
        write_pending(
            root,
            {
                "target": args.target,
                "backup": str(backup),
                "state": str(state_path) if state_path is not None else "",
                "started_at": int(time.time()),
                "started_once": False,
            },
        )
    except OSError as exc:
        log(log_path, f"pending marker not written: {exc}")
    error = ""
    try:
        apply_tree(staging, root, log_path, progress, backup)
        log(log_path, "update applied")
    except Exception as exc:
        error = f"安装失败：{str(exc)[:200]}"
        log(log_path, f"update failed: {exc}")
        try:
            restore_tree(root, backup, log_path)
            log(log_path, "rolled back: previous files restored")
        except Exception as rollback_exc:
            log(log_path, f"rollback failed: {rollback_exc}")
            error = f"安装失败且回滚未完成：{str(rollback_exc)[:160]}"
        clear_pending(root)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        try:
            archive.unlink(missing_ok=True)
        except OSError:
            pass
    if error:
        # 保留失败原因，启动后的版本核对不会再覆盖它
        if state_path is not None:
            write_state(state_path, status="failed", percent=None, detail="", error=error)
    else:
        progress(97, "正在重启服务", "restarting")
    stop_server(max(0, args.pid), log_path)
    try:
        start_server(root, args.python, log_path, max(0, args.pid))
    except Exception as exc:
        log(log_path, f"restart failed: {exc}")
        if state_path is not None and not error:
            write_state(state_path, status="failed", error=f"重启失败：{str(exc)[:200]}")
        return 1
    return 1 if error else 0


if __name__ == "__main__":
    raise SystemExit(main())
