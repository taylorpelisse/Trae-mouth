"""多 worker 协调：跨进程锁与主 worker 选举。

状态全部放在 SQLite 的 runtime_locks 表里，不依赖额外服务：
- 主 worker（leader）持有带过期时间的租约并定时续期；退出后其他 worker 在
  租约到期后自动接管，后台定时任务只在 leader 上执行。
- 其他临时锁（令牌刷新等）按「名字 + 持有者 + 过期时间」记录，持有者崩溃后
  到期自动释放。
"""

from __future__ import annotations

import os
import socket
import time
import uuid
from typing import Any

LEADER_LOCK = "leader"
DEFAULT_LEASE = 30.0


def acquire_instance_lock(path: os.PathLike[str] | str) -> int:
    """单实例文件锁：同一数据目录只允许一个服务（主进程或单进程）运行。"""

    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"1")
        os.lseek(fd, 0, os.SEEK_SET)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise RuntimeError(
            "another Trae Mouth instance is already using this data directory"
        ) from exc
    return fd


def release_instance_lock(fd: int) -> None:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        os.close(fd)


def acquire_file_lock_wait(
    path: os.PathLike[str] | str, timeout: float = 60.0
) -> int:
    """阻塞式获取文件锁，超时抛出 RuntimeError。"""

    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        try:
            return acquire_instance_lock(path)
        except RuntimeError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


def pid_alive(pid: int) -> bool:
    """进程是否仍在运行。Windows 上不能用 os.kill(pid, 0)，会直接结束进程。"""

    if pid <= 0:
        return True
    try:
        if os.name == "nt":
            import ctypes

            handle = ctypes.windll.kernel32.OpenProcess(
                0x1000, False, int(pid)
            )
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
        os.kill(pid, 0)
        return True
    except OSError:
        return False
    except Exception:
        return True


def owner_id(prefix: str = "") -> str:
    """跨进程唯一的持有者标识：主机名 + 进程号 + 随机后缀。"""

    return f"{socket.gethostname()}:{os.getpid()}:{prefix}{uuid.uuid4().hex[:8]}"


def try_lock(db: Any, name: str, owner: str, ttl: float) -> bool:
    """尝试获取跨进程锁；成功（或本来由自己持有）返回 True。"""

    now = time.time()
    lease = max(1.0, float(ttl))
    with db.tx() as conn:
        conn.execute("DELETE FROM runtime_locks WHERE expires_at <= ?", (now,))
        conn.execute(
            "INSERT OR IGNORE INTO runtime_locks(name, owner, expires_at) "
            "VALUES(?,?,?)",
            (name, owner, now + lease),
        )
        row = conn.execute(
            "SELECT owner FROM runtime_locks WHERE name = ?", (name,)
        ).fetchone()
        if row is None or str(row["owner"]) != owner:
            return False
        conn.execute(
            "UPDATE runtime_locks SET expires_at = ? WHERE name = ? AND owner = ?",
            (now + lease, name, owner),
        )
        return True


def acquire_lock_wait(
    db: Any, name: str, owner: str, ttl: float, timeout: float
) -> bool:
    """在 timeout 秒内反复尝试拿锁，超时返回 False。"""

    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        try:
            if try_lock(db, name, owner, ttl):
                return True
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def release_lock(db: Any, name: str, owner: str) -> None:
    try:
        with db.tx() as conn:
            conn.execute(
                "DELETE FROM runtime_locks WHERE name = ? AND owner = ?",
                (name, owner),
            )
    except Exception:
        pass


class Coordinator:
    """每个 worker 一个；单 worker 模式直接视为常驻主 worker。"""

    def __init__(
        self,
        db: Any,
        *,
        enabled: bool = False,
        lease_seconds: float = DEFAULT_LEASE,
    ) -> None:
        self.db = db
        self.enabled = bool(enabled)
        self.lease_seconds = max(5.0, float(lease_seconds))
        self.owner = owner_id("leader-")
        self._leader = not self.enabled
        self._renew_at = 0.0
        self._retry_at = 0.0

    @property
    def is_leader(self) -> bool:
        return self._leader

    def ensure_leader(self) -> bool:
        """续租或尝试接管主 worker；返回当前是否为主 worker。"""

        if not self.enabled:
            self._leader = True
            return True
        now = time.time()
        if self._leader and now < self._renew_at:
            return True
        if not self._leader and now < self._retry_at:
            return False
        try:
            ok = try_lock(self.db, LEADER_LOCK, self.owner, self.lease_seconds)
        except Exception:
            ok = False
        now = time.time()
        self._leader = ok
        if ok:
            self._renew_at = now + max(1.0, self.lease_seconds / 3)
        else:
            self._retry_at = now + min(5.0, self.lease_seconds / 3)
        return ok

    def release(self) -> None:
        if not self.enabled:
            return
        release_lock(self.db, LEADER_LOCK, self.owner)
        self._leader = False
