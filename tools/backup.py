"""备份 data 目录：数据库 + 主密钥 + 可选 .env，打成一个 zip。

数据库不直接拷贝 .db 文件：WAL 模式下未落盘的事务会丢，还可能拿到半截写入。
这里用 sqlite3 的在线备份接口导出一致快照，再和密钥一起打包。

压缩包里附 manifest.sha256，逐文件记录 SHA-256，便于迁移后校验；
POSIX 上输出目录设为 0700、压缩包设为 0600。

用法：
    python tools/backup.py
    python tools/backup.py --data ./data --out ./backups --keep 7
    python tools/backup.py --root /path/to/trae-mouth
    python tools/backup.py --with-code          # 连源码与前端构建一起备份
    python tools/backup.py --without-media      # 不打包生成结果

退出码：0 成功；1 参数或读写错误；2 data 目录里没有数据库。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sqlite3
import sys
import tempfile
import time
import zipfile
from pathlib import Path

DB_NAME = "trae_mouth.db"
# 与数据目录同级、需要一起备份但不常变的文件
EXTRA_NAMES = ("master.key", "admin-password.txt", "trae_mouth.lock")
# --with-code 时额外打包的程序本体（容器里跑的就是这些）
CODE_PATHS = (
    "app",
    "admin-web/dist",
    "tools",
    "run.py",
    "requirements.txt",
    "requirements-dev.txt",
    ".env.example",
    "README.md",
    "Dockerfile",
)


def snapshot_db(source: Path, target: Path) -> None:
    """用在线备份接口导出一致快照；WAL 中的已提交事务也会包含。"""

    src = sqlite3.connect(str(source), timeout=30.0)
    try:
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def collect_extras(root: Path, data: Path) -> list[tuple[Path, str]]:
    items: list[tuple[Path, str]] = []
    for name in EXTRA_NAMES:
        path = data / name
        if path.is_file():
            items.append((path, name))
    env = root / ".env"
    # .env 里有管理员密码和 API Key，备份里保留一份，方便整机迁移
    if env.is_file():
        items.append((env, "env.txt"))
    return items


def collect_code(root: Path) -> list[tuple[Path, str]]:
    """--with-code 时收集程序本体；容器里跑的就是这些文件。"""

    items: list[tuple[Path, str]] = []
    for name in CODE_PATHS:
        path = root / name
        if path.is_file():
            items.append((path, f"code/{name}"))
            continue
        if not path.is_dir():
            continue
        for current in sorted(path.rglob("*")):
            if not current.is_file():
                continue
            relative = current.relative_to(root).as_posix()
            if "__pycache__" in relative or relative.endswith(".pyc"):
                continue
            items.append((current, f"code/{relative}"))
    return items


def collect_media(data: Path) -> list[tuple[Path, str]]:
    """把 data/media 下的图片、视频和封面一起打包。"""

    root = data / "media"
    if not root.is_dir():
        return []
    return [
        (current, f"media/{current.relative_to(root).as_posix()}")
        for current in sorted(root.rglob("*"))
        if current.is_file()
    ]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_archive(
    archive: Path,
    db_snapshot: Path,
    extras: list[tuple[Path, str]],
) -> None:
    lines: list[str] = []
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as handle:
        handle.write(db_snapshot, DB_NAME)
        lines.append(f"{_sha256(db_snapshot)}  {DB_NAME}")
        for path, name in extras:
            handle.write(path, name)
            lines.append(f"{_sha256(path)}  {name}")
        # 清单最后写，逐文件记录哈希；迁移后可比对完整性
        handle.writestr("manifest.sha256", "\n".join(lines) + "\n")


def restrict(path: Path, mode: int) -> None:
    """POSIX 上收紧权限；Windows 没有对应语义，静默跳过。"""

    if os.name != "posix":
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def prune(out: Path, keep: int) -> list[Path]:
    removed: list[Path] = []
    if keep <= 0:
        return removed
    archives = sorted(out.glob("backup-*.zip"), key=lambda item: item.name)
    for item in archives[:-keep]:
        try:
            item.unlink()
            removed.append(item)
        except OSError:
            pass
    return removed


def main() -> int:
    parser = argparse.ArgumentParser(description="备份 Trae Mouth 的 data 目录")
    parser.add_argument(
        "--root",
        default=str(Path(__file__).resolve().parent.parent),
        help="项目根目录，默认是脚本所在目录的上一级",
    )
    parser.add_argument("--data", default="", help="data 目录，默认 <root>/data")
    parser.add_argument("--out", default="", help="备份输出目录，默认 <root>/backups")
    parser.add_argument("--keep", type=int, default=7, help="保留最近几份，0 表示不清理")
    parser.add_argument(
        "--with-code",
        action="store_true",
        help="同时备份源码与前端构建（容器内程序本体）",
    )
    parser.add_argument(
        "--without-media",
        action="store_true",
        help="不打包 data/media 下的生成结果",
    )
    args = parser.parse_args()

    root = Path(args.root).expanduser().resolve()
    data = Path(args.data).expanduser().resolve() if args.data else root / "data"
    out = Path(args.out).expanduser().resolve() if args.out else root / "backups"
    source = data / DB_NAME
    if not source.is_file():
        print(f"没有找到数据库：{source}", file=sys.stderr)
        return 2

    out.mkdir(parents=True, exist_ok=True)
    restrict(out, 0o700)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    archive = out / f"backup-{stamp}.zip"
    temp_dir = Path(tempfile.mkdtemp(prefix="tm-backup-"))
    temp_db = temp_dir / DB_NAME
    try:
        snapshot_db(source, temp_db)
        extras = collect_extras(root, data)
        if not args.without_media:
            extras += collect_media(data)
        if args.with_code:
            extras += collect_code(root)
        write_archive(archive, temp_db, extras)
        restrict(archive, 0o600)
    except (OSError, sqlite3.Error) as exc:
        print(f"备份失败：{exc}", file=sys.stderr)
        return 1
    finally:
        for item in temp_dir.glob("*"):
            try:
                item.unlink()
            except OSError:
                pass
        try:
            temp_dir.rmdir()
        except OSError:
            pass

    removed = prune(out, args.keep)
    size = archive.stat().st_size
    print(f"已备份：{archive}（{size / 1024:.1f} KB）")
    for item in removed:
        print(f"已清理：{item}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
