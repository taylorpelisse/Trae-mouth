"""重启辅助脚本：在主进程之外等待片刻，再结束旧实例并重新拉起 run.py。

独立运行，不引用 app 包，以免旧进程退出或代码改动影响重启动作。
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

GRACEFUL_STOP_SECONDS = 30.0


def log(log_path: Path, message: str) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [restart] {message}\n")
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(
                handle, ctypes.byref(code)
            ):
                return int(code.value) == 259
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _parent_pid(pid: int) -> int:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return -1
    try:
        return int(stat[stat.rfind(")") + 2 :].split()[1])
    except (ValueError, IndexError):
        return -1


def _parent_comm(parent: int) -> str:
    try:
        return Path(f"/proc/{parent}/comm").read_text().strip()
    except OSError:
        return ""


def _under_systemd(pid: int) -> bool:
    """服务进程是否由 systemd 直接托管；托管时退出后由 systemd 自动拉起。"""

    if os.name == "nt" or pid <= 0 or not os.environ.get("INVOCATION_ID"):
        return False
    if not Path("/run/systemd/system").is_dir():
        return False
    parent = _parent_pid(pid)
    if parent <= 0:
        return False
    return parent == 1 or _parent_comm(parent) == "systemd"


def _stop_posix(pid: int, log_path: Path) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as exc:
        log(log_path, f"stop pid={pid} failed: {exc}")
    deadline = time.monotonic() + GRACEFUL_STOP_SECONDS
    while time.monotonic() < deadline and _pid_alive(pid):
        time.sleep(0.2)
    if _pid_alive(pid):
        log(log_path, f"pid={pid} did not exit in {GRACEFUL_STOP_SECONDS}s; killing")
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError as exc:
            log(log_path, f"kill pid={pid} failed: {exc}")
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and _pid_alive(pid):
        time.sleep(0.2)


def _win_process_table() -> tuple[dict[int, list[int]], set[int]]:
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(PROCESSENTRY32W),
    ]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(PROCESSENTRY32W),
    ]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == INVALID_HANDLE_VALUE:
        return {}, set()
    children: dict[int, list[int]] = {}
    alive: set[int] = set()
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return children, alive
        while True:
            pid = int(entry.th32ProcessID)
            ppid = int(entry.th32ParentProcessID)
            alive.add(pid)
            children.setdefault(ppid, []).append(pid)
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snapshot)
    return children, alive


def _win_descendants(root_pid: int) -> list[int]:
    """root_pid 及其仍存活的全部后代；root 已退出时也能找到残留子进程。"""

    children, alive = _win_process_table()
    result: list[int] = []
    stack = [root_pid]
    seen = {root_pid}
    while stack:
        current = stack.pop()
        if current in alive:
            result.append(current)
        for child in children.get(current, ()):
            if child not in seen and child in alive:
                seen.add(child)
                stack.append(child)
    return result


def _kill_tree_windows(root_pid: int, log_path: Path) -> None:
    exclude = {os.getpid()}
    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline:
        targets = [pid for pid in _win_descendants(root_pid) if pid not in exclude]
        if not targets:
            break
        # 先结束根进程，避免主进程在清理过程中又拉起新 worker
        targets.sort(key=lambda pid: (pid != root_pid,))
        for pid in targets:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        # 留出退出时间，再复查是否还有残留子进程
        time.sleep(0.2)
    log(log_path, f"stopped process tree pid={root_pid}")


def _start_server(root: Path, python: str, log_path: Path) -> None:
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--log", default="")
    parser.add_argument("--delay", type=float, default=1.5)
    args = parser.parse_args()

    root = Path(args.root).resolve()
    log_path = Path(args.log) if args.log else root / "data" / "restart.log"
    pid = int(args.pid)
    if pid <= 0:
        log(log_path, "invalid pid")
        return 2
    if args.delay > 0:
        time.sleep(args.delay)

    systemd = _under_systemd(pid)
    log(log_path, f"restart helper started root={root} pid={pid} systemd={systemd}")
    if systemd:
        _stop_posix(pid, log_path)
        log(log_path, "left restart to systemd")
        return 0

    if os.name == "nt":
        _kill_tree_windows(pid, log_path)
    else:
        _stop_posix(pid, log_path)
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and _pid_alive(pid):
        time.sleep(0.1)
    time.sleep(0.3)
    try:
        _start_server(root, args.python, log_path)
    except Exception as exc:  # noqa: BLE001
        log(log_path, f"start failed: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
