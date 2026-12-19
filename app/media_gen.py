"""图片/视频生成：账号选择、上游调用、文件落盘与历史记录。

上游协议来自 Trae 客户端 3.4.25：
- 图片：GET /api/ide/v1/text_to_image?prompt=&image_size=，
  x-ide-sign = md5(prompt.lower() + image_size + SALT)
- 视频：POST /api/ide/v1/tool_text_to_video_stream（SSE），
  结果里的 TOS uri 再通过 /api/ide/v1/get_resource_url 换签名 URL
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

from .accounts.store import AccountStore, STATUS_ACTIVE
from .api_keys import ApiKeyStore
from .config import Config
from .db import Database
from .security import now_ts
from .upstream import activity, ide_upload
from .upstream.catalog import ide_headers

logger = logging.getLogger(__name__)

SALT = "D39&a9..f0+c2-b5e.@"
IMAGE_MODEL = "seedream_5"
VIDEO_MODEL = "doubao-seedance-2-0-mini"
IMAGE_ENDPOINT = "/v1/images/generations"
VIDEO_ENDPOINT = "/v1/videos/generations"

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

BILL_BILL = "bill"
BILL_OBSERVED = "observed"
BILL_UNMETERED = "unmetered"
BILL_UNKNOWN = "unknown"

IMAGE_STANDARD_SIZE = "1024x1024"
# 空串或 auto 表示不传 image_size，由上游按默认 1920×1920 出图
IMAGE_AUTO_SIZE = "auto"
# 上游 tool_text_to_image 的面积下限（= 2560×1440），低于它会被拒绝
IMAGE_MIN_AREA = 2560 * 1440
# 上游未验证更宽的取值，按 4096 保守限制单边
IMAGE_MAX_SIDE = 4096
IMAGE_RATIOS = ("1:1", "16:9", "9:16", "3:2", "4:3", "21:9")
# 控制台预设尺寸；自定义尺寸不在此列
IMAGE_SIZES = (
    IMAGE_STANDARD_SIZE,
    "2048x2048",
    "2560x1440",
    "3840x2160",
    "4096x4096",
)
VIDEO_RESOLUTIONS = ("480p", "720p")
VIDEO_RATIOS = ("adaptive", "16:9", "9:16", "1:1", "4:3", "3:4", "21:9")
VIDEO_DURATIONS = (5, 10, 15, 20)
MAX_IMAGE_REFS = 2
MAX_VIDEO_REFS = 2
UPLOAD_LIMITS = {
    "image": 15 * 1024 * 1024,
    "video": 100 * 1024 * 1024,
}
# 这些状态说明当前域名不可用或网关超时，换下一个域名重试；其余 4xx 直接报错
_RETRY_HOST_STATUSES = {404, 405, 408, 410, 429, 500, 501, 502, 503, 504}


def image_sign(prompt: str, size: str) -> str:
    return hashlib.md5(
        (str(prompt or "").lower() + str(size or "") + SALT).encode("utf-8")
    ).hexdigest()


def normalize_image_size(value: Any) -> str:
    """统一尺寸写法：去空格、转小写、全角 × 换成 x。"""

    return "".join(str(value or "").split()).lower().replace("×", "x")


def parse_image_size(value: Any) -> Optional[tuple[int, int]]:
    """解析「宽x高」，非法返回 None。"""

    parts = normalize_image_size(value).split("x")
    if len(parts) != 2:
        return None
    try:
        width, height = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if width <= 0 or height <= 0:
        return None
    return width, height


def image_size_error(value: Any) -> str:
    """校验生图尺寸：合法返回空串，否则返回中文提示。"""

    text = normalize_image_size(value)
    # 空串代表交给上游默认（1920×1920），标准档走另一条接口
    if not text or text in (IMAGE_AUTO_SIZE, IMAGE_STANDARD_SIZE):
        return ""
    parsed = parse_image_size(text)
    if parsed is None:
        return "尺寸格式应为 宽x高（如 2560x1440），也可以填 auto"
    width, height = parsed
    if width > IMAGE_MAX_SIDE or height > IMAGE_MAX_SIDE:
        return f"单边不能超过 {IMAGE_MAX_SIDE} 像素，当前 {width}×{height}"
    area = width * height
    if area < IMAGE_MIN_AREA:
        return (
            "高分辨率尺寸面积至少 3,686,400 像素（约 2560×1440），"
            f"当前 {width}×{height} 只有 {area} 像素"
        )
    return ""


def _even_up(value: float) -> int:
    """向上取整到偶数，奇数边容易被上游裁掉一行/一列。"""

    number = int(math.ceil(value))
    return number + 1 if number % 2 else number


def _fit_image_size(width: int, height: int) -> str:
    """按宽高比等比缩放：面积补到下限、单边压到上限，返回偶数宽高。"""

    scale = 1.0
    area = width * height
    if area < IMAGE_MIN_AREA:
        scale = math.sqrt(IMAGE_MIN_AREA / area)
    longest = max(width, height) * scale
    if longest > IMAGE_MAX_SIDE:
        scale *= IMAGE_MAX_SIDE / longest
    out_width = min(IMAGE_MAX_SIDE, _even_up(width * scale))
    out_height = min(IMAGE_MAX_SIDE, _even_up(height * scale))
    return f"{out_width}x{out_height}"


def size_for_ratio(ratio: str) -> str:
    """按比例算一个满足最小面积要求的尺寸，比例不认识时回退 2048x2048。"""

    parts = str(ratio or "").strip().split(":")
    if len(parts) != 2:
        return "2048x2048"
    try:
        width, height = int(parts[0]), int(parts[1])
    except ValueError:
        return "2048x2048"
    if width <= 0 or height <= 0:
        return "2048x2048"
    return _fit_image_size(width, height)


def size_for_reference(width: Any, height: Any) -> str:
    """按参考图宽高比等比放大到满足最小面积；非法输入回退 2048x2048。"""

    try:
        ref_width, ref_height = int(width), int(height)
    except (TypeError, ValueError):
        return "2048x2048"
    if ref_width <= 0 or ref_height <= 0:
        return "2048x2048"
    return _fit_image_size(ref_width, ref_height)


def _image_ext(body: bytes) -> str:
    if body[:4] == b"\x89PNG":
        return ".png"
    return ".jpg"


def _find_uri(node: Any) -> str:
    if isinstance(node, dict):
        if isinstance(node.get("uri"), str):
            return node["uri"]
        for value in node.values():
            found = _find_uri(value)
            if found:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_uri(value)
            if found:
                return found
    return ""


def _image_mime(body: bytes) -> str:
    if body[:4] == b"\x89PNG":
        return "image/png"
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "image/webp"
    if body[:6] in {b"GIF87a", b"GIF89a"}:
        return "image/gif"
    return "image/jpeg"


def _upload_meta(kind: str, raw: bytes) -> tuple[str, str]:
    if kind == "image":
        if not (
            raw[:4] == b"\x89PNG"
            or raw[:2] == b"\xff\xd8"
            or (raw[:4] == b"RIFF" and raw[8:12] == b"WEBP")
            or raw[:6] in {b"GIF87a", b"GIF89a"}
        ):
            raise ValueError("参考图只支持 PNG/JPEG/WebP/GIF")
        mime = _image_mime(raw)
        suffix = {
            "image/png": ".png",
            "image/webp": ".webp",
            "image/gif": ".gif",
        }.get(mime, ".jpg")
        return mime, suffix
    if kind == "video":
        if len(raw) >= 12 and raw[4:8] == b"ftyp":
            return "video/mp4", ".mp4"
        raise ValueError("参考视频只支持 MP4")
    raise ValueError("不支持的参考文件类型")


def _mp4_duration_ms(raw: bytes) -> int:
    """读取 MP4 ``moov/mvhd`` 的时长，返回毫秒；解析失败返回 0。"""

    def atoms(start: int, end: int):
        pos = start
        while pos + 8 <= end:
            size = int.from_bytes(raw[pos:pos + 4], "big")
            kind = raw[pos + 4:pos + 8]
            header = 8
            if size == 1:
                if pos + 16 > end:
                    break
                size = int.from_bytes(raw[pos + 8:pos + 16], "big")
                header = 16
            elif size == 0:
                size = end - pos
            if size < header or pos + size > end:
                break
            yield kind, pos + header, pos + size
            pos += size

    def find(start: int, end: int, wanted: bytes) -> Optional[tuple[int, int]]:
        for kind, body_start, body_end in atoms(start, end):
            if kind == wanted:
                return body_start, body_end
            if kind in {b"moov", b"trak", b"mdia"}:
                found = find(body_start, body_end, wanted)
                if found:
                    return found
        return None

    box = find(0, len(raw), b"mvhd")
    if box is None:
        return 0
    start, end = box
    version = raw[start] if start < end else 0
    if version == 1:
        if start + 32 > end:
            return 0
        timescale = int.from_bytes(raw[start + 20:start + 24], "big")
        duration = int.from_bytes(raw[start + 24:start + 32], "big")
    else:
        if start + 20 > end:
            return 0
        timescale = int.from_bytes(raw[start + 12:start + 16], "big")
        duration = int.from_bytes(raw[start + 16:start + 20], "big")
    if timescale <= 0 or duration <= 0:
        return 0
    return int(duration * 1000 / timescale)


def _balance(payload: Any) -> Optional[float]:
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    value = data.get("total_balance")
    if value is None:
        nested = data.get("data")
        if isinstance(nested, dict):
            value = nested.get("total_balance")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class MediaStore:
    """media_jobs 表读写。"""

    FIELDS = {
        "status", "progress", "file_path", "poster_path", "upstream_uri",
        "account_id", "model", "credits", "billing_type", "error", "finished_at",
    }

    def __init__(self, db: Database) -> None:
        self.db = db

    def create(
        self,
        *,
        kind: str,
        prompt: str,
        params: dict[str, Any],
        account_id: str,
        api_key_id: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex
        now = now_ts()
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO media_jobs(id, kind, prompt, params, status, "
                "account_id, api_key_id, idempotency_key, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    job_id,
                    kind,
                    prompt,
                    json.dumps(params, ensure_ascii=False),
                    STATUS_QUEUED,
                    account_id,
                    api_key_id,
                    idempotency_key,
                    now,
                ),
            )
        return self.get(job_id) or {}

    def get(self, job_id: str) -> Optional[dict[str, Any]]:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM media_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return self._row(row) if row else None

    def owned(self, job_id: str, api_key_id: str) -> Optional[dict[str, Any]]:
        job = self.get(job_id)
        if job is None:
            return None
        if str(job.get("api_key_id") or "") != str(api_key_id or ""):
            return None
        return job

    def find_idempotent(
        self, kind: str, idempotency_key: str, api_key_id: str
    ) -> Optional[dict[str, Any]]:
        if not idempotency_key:
            return None
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM media_jobs WHERE kind = ? AND idempotency_key = ? "
                "AND api_key_id = ? ORDER BY created_at DESC LIMIT 1",
                (kind, idempotency_key, api_key_id),
            ).fetchone()
        return self._row(row) if row else None

    def list(
        self,
        kind: str,
        limit: int = 200,
        offset: int = 0,
        query: str = "",
        status: str = "",
    ) -> list[dict[str, Any]]:
        where = ["kind = ?"]
        params: list[Any] = [kind]
        if query.strip():
            where.append("prompt LIKE ?")
            params.append(f"%{query.strip()}%")
        if status.strip():
            where.append("status = ?")
            params.append(status.strip())
        params.extend([max(1, min(500, int(limit))), max(0, int(offset))])
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM media_jobs WHERE " + " AND ".join(where) + " "
                "ORDER BY created_at DESC LIMIT ? OFFSET ?",
                params,
            ).fetchall()
        return [self._row(row) for row in rows]

    def count(self, kind: str, query: str = "", status: str = "") -> int:
        where = ["kind = ?"]
        params: list[Any] = [kind]
        if query.strip():
            where.append("prompt LIKE ?")
            params.append(f"%{query.strip()}%")
        if status.strip():
            where.append("status = ?")
            params.append(status.strip())
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM media_jobs WHERE "
                + " AND ".join(where),
                params,
            ).fetchone()
        return int(row["n"] or 0) if row else 0

    def stats(self) -> dict[str, dict[str, int]]:
        result: dict[str, dict[str, int]] = {}
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT kind, status, file_path, poster_path FROM media_jobs"
            ).fetchall()
        for row in rows:
            kind = str(row["kind"] or "")
            item = result.setdefault(
                kind,
                {"count": 0, "succeeded": 0, "failed": 0, "bytes": 0},
            )
            item["count"] += 1
            if row["status"] == STATUS_SUCCEEDED:
                item["succeeded"] += 1
            elif row["status"] == STATUS_FAILED:
                item["failed"] += 1
            for key in ("file_path", "poster_path"):
                raw = str(row[key] or "")
                if not raw:
                    continue
                try:
                    item["bytes"] += Path(raw).stat().st_size
                except OSError:
                    pass
        return result

    def update(self, job_id: str, **fields: Any) -> None:
        clean = {key: value for key, value in fields.items() if key in self.FIELDS}
        if not clean:
            return
        assignments = ", ".join(f"{key} = ?" for key in clean)
        with self.db.tx() as conn:
            conn.execute(
                f"UPDATE media_jobs SET {assignments} WHERE id = ?",
                (*clean.values(), job_id),
            )

    def delete(self, job_id: str) -> Optional[dict[str, Any]]:
        job = self.get(job_id)
        if job is None:
            return None
        with self.db.tx() as conn:
            conn.execute("DELETE FROM media_jobs WHERE id = ?", (job_id,))
        return job

    def fail_stale(self) -> int:
        """进程重启后，上次没跑完的任务不会再有人推进。"""

        with self.db.tx() as conn:
            cursor = conn.execute(
                "UPDATE media_jobs SET status = ?, error = ?, billing_type = ?, "
                "finished_at = ? WHERE status IN (?, ?)",
                (
                    STATUS_FAILED,
                    "服务重启，任务中断",
                    BILL_UNKNOWN,
                    now_ts(),
                    STATUS_QUEUED,
                    STATUS_RUNNING,
                ),
            )
            return int(cursor.rowcount or 0)

    @staticmethod
    def _row(row: Any) -> dict[str, Any]:
        data = dict(row)
        try:
            data["params"] = json.loads(data.get("params") or "{}")
        except (TypeError, ValueError):
            data["params"] = {}
        data["credits"] = round(float(data.get("credits") or 0), 4)
        return data


class MediaService:
    """后台任务：一次生成对应一条 media_jobs。"""

    def __init__(
        self,
        *,
        config: Config,
        db: Database,
        accounts: AccountStore,
        api_keys: ApiKeyStore,
        ensure_device: Callable[..., Any],
        transport: Optional[httpx.AsyncBaseTransport] = None,
        fail_stale_on_init: bool = True,
    ) -> None:
        self.config = config
        self.accounts = accounts
        self.api_keys = api_keys
        self.ensure_device = ensure_device
        self.transport = transport
        self.store = MediaStore(db)
        self.root = Path(config.data_dir) / "media"
        self.uploads = self.root / "uploads"
        try:
            self.uploads.mkdir(parents=True, exist_ok=True)
            self._cleanup_uploads()
        except OSError:
            logger.debug("failed to prepare media upload directory", exc_info=True)
        if fail_stale_on_init:
            try:
                self.store.fail_stale()
            except Exception:  # noqa: BLE001
                logger.debug("failed to mark stale media jobs", exc_info=True)
        self._busy: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        self._job_tasks: dict[str, asyncio.Task] = {}

    # ---------- 参考文件 ----------

    def _cleanup_uploads(self, max_age: int = 6 * 3600) -> None:
        cutoff = time.time() - max_age
        for path in self.uploads.glob("*"):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
            except OSError:
                logger.debug("failed to remove stale upload %s", path, exc_info=True)

    def save_upload(self, kind: str, raw: bytes) -> dict[str, Any]:
        limit = UPLOAD_LIMITS.get(kind)
        if limit is None:
            raise ValueError("不支持的参考文件类型")
        if not raw:
            raise ValueError("参考文件为空")
        if len(raw) > limit:
            raise ValueError(f"参考文件不能超过 {limit // (1024 * 1024)} MB")
        _, suffix = _upload_meta(kind, raw)
        upload_id = uuid.uuid4().hex
        self.uploads.mkdir(parents=True, exist_ok=True)
        (self.uploads / f"{upload_id}{suffix}").write_bytes(raw)
        return {"id": upload_id, "kind": kind, "size": len(raw)}

    def _upload_path(self, upload_id: str) -> Optional[Path]:
        if len(upload_id) != 32 or any(c not in "0123456789abcdef" for c in upload_id):
            return None
        for suffix in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".mov"):
            path = self.uploads / f"{upload_id}{suffix}"
            if path.exists():
                return path
        return None

    def _resolve_uploads(self, upload_ids: list[str], kind: str) -> list[Path]:
        limit = MAX_IMAGE_REFS if kind == "image" else MAX_VIDEO_REFS
        if len(upload_ids) > limit:
            raise RuntimeError(f"最多上传 {limit} 个参考文件")
        paths = []
        for upload_id in upload_ids:
            path = self._upload_path(upload_id)
            if path is None:
                raise RuntimeError("参考文件已失效，请重新上传")
            paths.append(path)
        return paths

    def _drop_uploads(self, paths: list[Path]) -> None:
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.debug("failed to remove upload %s", path, exc_info=True)

    # ---------- 对外 ----------

    def start_image(
        self,
        prompt: str,
        size: str,
        *,
        watermark: bool = False,
        reference_ids: Optional[list[str]] = None,
        api_key_id: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        refs = self._resolve_uploads(reference_ids or [], "image")
        try:
            account = self._pick_account()
        except BaseException:
            self._drop_uploads(refs)
            raise
        self._busy.add(account.id)
        try:
            job = self.store.create(
                kind="image",
                prompt=prompt,
                params={
                    "size": size,
                    "watermark": bool(watermark),
                    "ref_count": len(refs),
                },
                account_id=account.id,
                api_key_id=api_key_id,
                idempotency_key=idempotency_key,
            )
            self._spawn(
                job["id"],
                self._run_image(
                    job["id"], account, prompt, size, watermark, refs, api_key_id
                ),
            )
            return job
        except BaseException:
            self._busy.discard(account.id)
            self._drop_uploads(refs)
            raise

    def start_video(
        self,
        prompt: str,
        resolution: str,
        ratio: str,
        duration: int,
        *,
        watermark: bool = False,
        image_ids: Optional[list[str]] = None,
        video_id: str = "",
        api_key_id: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        images = self._resolve_uploads(image_ids or [], "image")
        videos = self._resolve_uploads([video_id] if video_id else [], "video")
        video_ref = videos[0] if videos else None
        try:
            account = self._pick_account()
        except BaseException:
            self._drop_uploads(images + videos)
            raise
        self._busy.add(account.id)
        try:
            job = self.store.create(
                kind="video",
                prompt=prompt,
                params={
                    "resolution": resolution,
                    "ratio": ratio,
                    "duration": duration,
                    "watermark": bool(watermark),
                    "ref_count": len(images),
                    "video_ref": bool(video_ref),
                },
                account_id=account.id,
                api_key_id=api_key_id,
                idempotency_key=idempotency_key,
            )
            self._spawn(
                job["id"],
                self._run_video(
                    job["id"],
                    account,
                    prompt,
                    resolution,
                    ratio,
                    duration,
                    watermark,
                    images,
                    video_ref,
                    api_key_id,
                ),
            )
            return job
        except BaseException:
            self._busy.discard(account.id)
            self._drop_uploads(images + videos)
            raise

    def cancel(self, job_id: str) -> Optional[dict[str, Any]]:
        job = self.store.get(job_id)
        if job is None:
            return None
        if job["status"] not in {STATUS_QUEUED, STATUS_RUNNING}:
            return job
        task = self._job_tasks.get(job_id)
        if task is not None and task.done():
            return self.store.get(job_id)
        self.store.update(
            job_id,
            status=STATUS_CANCELLED,
            error="已取消",
            billing_type=BILL_UNKNOWN,
            finished_at=now_ts(),
            progress="",
        )
        if task is not None:
            task.cancel()
        self._busy.discard(str(job.get("account_id") or ""))
        endpoint = IMAGE_ENDPOINT if job["kind"] == "image" else VIDEO_ENDPOINT
        model = IMAGE_MODEL if job["kind"] == "image" else VIDEO_MODEL
        self.api_keys.add_event(
            request_id=job_id,
            api_key_id=str(job.get("api_key_id") or ""),
            account_id=str(job.get("account_id") or ""),
            model=model,
            endpoint=endpoint,
            status=499,
            error="cancelled",
            billing_ok=False,
            billing_type=BILL_UNKNOWN,
        )
        return self.store.get(job_id)

    def retry(self, job_id: str) -> dict[str, Any]:
        job = self.store.get(job_id)
        if job is None:
            raise RuntimeError("任务不存在")
        if job["status"] not in {STATUS_FAILED, STATUS_CANCELLED}:
            raise RuntimeError("只有失败或已取消的任务可以重试")
        params = job.get("params") or {}
        if int(params.get("ref_count") or 0) or params.get("video_ref"):
            raise RuntimeError("带参考素材的任务不能一键重试")
        if job["kind"] == "image":
            return self.start_image(
                job["prompt"],
                str(params.get("size") or IMAGE_STANDARD_SIZE),
                watermark=bool(params.get("watermark")),
                api_key_id=str(job.get("api_key_id") or ""),
            )
        return self.start_video(
            job["prompt"],
            str(params.get("resolution") or "720p"),
            str(params.get("ratio") or "adaptive"),
            int(params.get("duration") or 5),
            watermark=bool(params.get("watermark")),
            api_key_id=str(job.get("api_key_id") or ""),
        )

    def public(self, job: dict[str, Any]) -> dict[str, Any]:
        item = dict(job)
        item["file_url"] = (
            f"/admin/api/features/media/{job['id']}" if job.get("file_path") else ""
        )
        item["poster_url"] = (
            f"/admin/api/features/media/{job['id']}/poster"
            if job.get("poster_path")
            else ""
        )
        item.pop("file_path", None)
        item.pop("poster_path", None)
        item.pop("upstream_uri", None)
        item.pop("api_key_id", None)
        started = int(job.get("created_at") or 0)
        finished = int(job.get("finished_at") or 0)
        item["latency_ms"] = (
            max(0, finished - started) * 1000 if started and finished else 0
        )
        return item

    def media_path(self, job_id: str, poster: bool = False) -> Optional[Path]:
        job = self.store.get(job_id)
        if not job:
            return None
        raw = job.get("poster_path" if poster else "file_path") or ""
        if not raw:
            return None
        path = Path(raw)
        try:
            path.resolve().relative_to(self.root.resolve())
        except (OSError, ValueError):
            return None
        return path if path.exists() else None

    def delete(self, job_id: str) -> bool:
        job = self.store.delete(job_id)
        if job is None:
            return False
        for key in ("file_path", "poster_path"):
            raw = job.get(key) or ""
            if not raw:
                continue
            try:
                Path(raw).unlink(missing_ok=True)
            except OSError:
                logger.warning("failed to remove media file %s", raw)
        return True

    def cleanup_expired(self, days: int) -> int:
        if days <= 0:
            return 0
        cutoff = now_ts() - days * 86400
        with self.store.db.read() as conn:
            rows = conn.execute(
                "SELECT id FROM media_jobs WHERE created_at < ? "
                "AND status IN (?, ?, ?)",
                (
                    cutoff,
                    STATUS_SUCCEEDED,
                    STATUS_FAILED,
                    STATUS_CANCELLED,
                ),
            ).fetchall()
        removed = 0
        for row in rows:
            if self.delete(str(row["id"])):
                removed += 1
        if removed:
            logger.info("cleaned %d expired media jobs", removed)
        return removed

    # ---------- 账号与请求 ----------

    def _pick_account(self) -> Any:
        records = [
            item
            for item in self.accounts.list()
            if item.status == STATUS_ACTIVE
            and getattr(item, "model_requests_enabled", True)
            and item.id not in self._busy
        ]
        if not records:
            raise RuntimeError("没有可用的账号")
        records.sort(key=lambda item: item.last_used_at or 0)
        return records[0]

    def _spawn(self, job_id: str, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        self._job_tasks[job_id] = task

        def done(_: asyncio.Task) -> None:
            self._tasks.discard(task)
            if self._job_tasks.get(job_id) is task:
                self._job_tasks.pop(job_id, None)

        task.add_done_callback(done)

    def _headers(self, account: Any, accept: str) -> tuple[dict[str, str], Any, str]:
        secrets = self.accounts.get_secrets(account.id)
        device = self.ensure_device(self.accounts, account.id, self.config)
        headers = ide_headers(
            self.config, secrets.token, account.user_id, device, function="chat_v3"
        )
        headers["Accept"] = accept
        return headers, device, secrets.token

    def _hosts(self, *, prefer_gateway: bool = False) -> list[str]:
        order = (
            (self.config.model_gateway, self.config.usage_api_host)
            if prefer_gateway
            else (self.config.usage_api_host, self.config.model_gateway)
        )
        values = []
        for host in order:
            base = str(host or "").rstrip("/")
            if base and base not in values:
                values.append(base)
        return values

    async def _credit_snapshot(
        self, token: str, device: Any, label: str
    ) -> Optional[float]:
        try:
            return _balance(
                await activity.credit_usage(
                    self.config, token, device, transport=self.transport
                )
            )
        except Exception:  # noqa: BLE001
            logger.debug("credit snapshot %s failed", label, exc_info=True)
            return None

    async def _run_image(
        self,
        job_id: str,
        account: Any,
        prompt: str,
        size: str,
        watermark: bool,
        refs: list[Path],
        api_key_id: str,
    ) -> None:
        started = time.time()
        self.store.update(job_id, status=STATUS_RUNNING, model=IMAGE_MODEL)
        high_res = size != IMAGE_STANDARD_SIZE
        before_balance: Optional[float] = None
        upstream_uri = ""
        try:
            if size == IMAGE_STANDARD_SIZE and (watermark or refs):
                raise RuntimeError("标准尺寸不支持参考图或水印")
            headers, device, token = self._headers(
                account, "image/avif,image/webp,image/png,image/*,*/*;q=0.8"
            )
            resource_ids: list[str] = []
            for path in refs:
                raw = path.read_bytes()
                mime, _ = _upload_meta("image", raw)
                data_url = "data:" + mime + ";base64," + base64.b64encode(raw).decode("ascii")
                resource_id = await ide_upload.upload_image(
                    self.config,
                    token,
                    account.user_id,
                    device,
                    data_url,
                    account_id=account.id,
                    transport=self.transport,
                )
                if not resource_id:
                    raise RuntimeError("参考图上传失败")
                resource_ids.append(resource_id)
            if high_res:
                before_balance = await self._credit_snapshot(
                    token, device, "before image"
                )
            body = b""
            content_type = ""
            last_error = ""
            async with httpx.AsyncClient(
                transport=self.transport,
                timeout=httpx.Timeout(120),
                follow_redirects=True,
            ) as client:
                # 高清生图耗时较长：优先走主网关（trae-api-cn），
                # 独立用量域名的 CDN 约 30 秒即返回 504，容易截断 2K/4K 生成
                hosts = (
                    self._hosts(prefer_gateway=True)
                    if high_res
                    else self._hosts()
                )
                for base in hosts:
                    try:
                        if high_res:
                            json_headers = dict(headers)
                            json_headers["Content-Type"] = "application/json"
                            payload = {
                                "prompt": prompt,
                                "watermark": bool(watermark),
                            }
                            # auto/空串时不传 image_size，上游才会用默认 1920×1920
                            if size and size != IMAGE_AUTO_SIZE:
                                payload["image_size"] = size
                            if resource_ids:
                                payload["image_urls"] = resource_ids
                            resp = await client.post(
                                f"{base}/api/ide/v1/tool_text_to_image",
                                json=payload,
                                headers=json_headers,
                            )
                            if resp.status_code in _RETRY_HOST_STATUSES:
                                last_error = f"{base} HTTP {resp.status_code}"
                                continue
                            if resp.status_code != 200:
                                raise RuntimeError(
                                    f"图片生成失败：HTTP {resp.status_code} "
                                    f"{resp.text[:200]}"
                                )
                            try:
                                payload = resp.json()
                            except ValueError as exc:
                                raise RuntimeError(
                                    f"图片生成失败：{resp.text[:200]}"
                                ) from exc
                            code = (
                                payload.get("code")
                                if isinstance(payload, dict)
                                else None
                            )
                            if code not in (None, 0):
                                message = (
                                    payload.get("message")
                                    if isinstance(payload, dict)
                                    else ""
                                )
                                raise RuntimeError(
                                    f"图片生成失败：{message or code}"
                                )
                            upstream_uri = _find_uri(payload)
                            if not upstream_uri:
                                raise RuntimeError("图片生成失败：没有返回图片地址")
                            resource = await client.post(
                                f"{base}/api/ide/v1/get_resource_url",
                                json={"uri_list": [upstream_uri]},
                                headers=json_headers,
                            )
                            if resource.status_code != 200:
                                raise RuntimeError(
                                    f"获取图片地址失败：HTTP {resource.status_code} "
                                    f"{resource.text[:200]}"
                                )
                            try:
                                resource_data = resource.json()
                            except ValueError as exc:
                                raise RuntimeError("获取图片地址失败：返回不是 JSON") from exc
                            url_map = (
                                resource_data.get("url_map")
                                if isinstance(resource_data, dict)
                                else {}
                            ) or {}
                            if not url_map and isinstance(resource_data, dict):
                                nested = resource_data.get("data")
                                if isinstance(nested, dict):
                                    url_map = nested.get("url_map") or {}
                            image_url = (
                                url_map.get(upstream_uri)
                                if isinstance(url_map, dict)
                                else ""
                            )
                            if not image_url:
                                raise RuntimeError("图片地址为空")
                            download = await client.get(image_url)
                            if download.status_code != 200 or not download.content:
                                raise RuntimeError(
                                    f"图片下载失败：HTTP {download.status_code}"
                                )
                            body = download.content
                            content_type = download.headers.get("content-type") or ""
                        else:
                            get_headers = dict(headers)
                            get_headers.pop("Content-Type", None)
                            get_headers["x-ide-sign"] = image_sign(prompt, size)
                            resp = await client.get(
                                f"{base}/api/ide/v1/text_to_image",
                                params={"prompt": prompt, "image_size": size},
                                headers=get_headers,
                            )
                            if resp.status_code in _RETRY_HOST_STATUSES:
                                last_error = f"{base} HTTP {resp.status_code}"
                                continue
                            if resp.status_code != 200:
                                raise RuntimeError(
                                    f"图片生成失败：HTTP {resp.status_code} "
                                    f"{resp.text[:200]}"
                                )
                            body = resp.content
                            content_type = resp.headers.get("content-type") or ""
                        break
                    except httpx.HTTPError as exc:
                        # 生图已成功后再出错（取地址/下载中断）不能换域名重来，
                        # 否则会重复生成、重复扣积分
                        if high_res and upstream_uri:
                            raise
                        # 超时、连接中断等网络问题同样换下一个域名重试
                        last_error = f"{base} {type(exc).__name__}: {exc}"
                        continue
            if not body:
                raise RuntimeError(f"图片生成失败：{last_error or '空响应'}")
            if body[:4] == b"\x89PNG" or body[:3] == b"\xff\xd8\xff":
                pass
            elif content_type.startswith("image/"):
                pass
            else:
                raise RuntimeError(body[:200].decode("utf-8", "replace") or "返回不是图片")

            folder = self.root / "images"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{job_id}{_image_ext(body)}"
            path.write_bytes(body)

            credits = 0.0
            billing = BILL_UNMETERED
            billing_ok = False
            if high_res:
                after_balance = await self._credit_snapshot(
                    token, device, "after image"
                )
                if before_balance is not None and after_balance is not None:
                    credits = round(max(0.0, before_balance - after_balance), 4)
                billing = BILL_OBSERVED if credits > 0 else BILL_UNKNOWN
                billing_ok = credits > 0

            finished = time.time()
            self.store.update(
                job_id,
                status=STATUS_SUCCEEDED,
                file_path=str(path),
                upstream_uri=upstream_uri,
                credits=credits,
                billing_type=billing,
                finished_at=now_ts(),
                progress="",
            )
            self.api_keys.add_event(
                request_id=job_id,
                api_key_id=api_key_id,
                account_id=account.id,
                model=IMAGE_MODEL,
                endpoint=IMAGE_ENDPOINT,
                status=200,
                latency_ms=int((finished - started) * 1000),
                credits=credits,
                billing_ok=billing_ok,
                billing_type=billing,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("image generation failed: %s", exc)
            self._fail(job_id, account, IMAGE_MODEL, IMAGE_ENDPOINT, started, exc)
        finally:
            self._busy.discard(account.id)
            self._drop_uploads(refs)

    async def _run_video(
        self,
        job_id: str,
        account: Any,
        prompt: str,
        resolution: str,
        ratio: str,
        duration: int,
        watermark: bool,
        image_refs: list[Path],
        video_ref: Optional[Path],
        api_key_id: str,
    ) -> None:
        started = time.time()
        self.store.update(job_id, status=STATUS_RUNNING, model=VIDEO_MODEL)
        before_balance: Optional[float] = None
        try:
            headers, device, token = self._headers(account, "text/event-stream")
            try:
                before_balance = _balance(
                    await activity.credit_usage(
                        self.config, token, device, transport=self.transport
                    )
                )
            except Exception:  # noqa: BLE001
                logger.debug("credit snapshot before video failed", exc_info=True)
            image_ids: list[str] = []
            for path in image_refs:
                raw = path.read_bytes()
                mime, _ = _upload_meta("image", raw)
                data_url = (
                    "data:" + mime + ";base64," + base64.b64encode(raw).decode("ascii")
                )
                resource_id = await ide_upload.upload_image(
                    self.config,
                    token,
                    account.user_id,
                    device,
                    data_url,
                    account_id=account.id,
                    transport=self.transport,
                )
                if not resource_id:
                    raise RuntimeError("参考图上传失败")
                image_ids.append(resource_id)
            video_id = ""
            video_duration_ms = 0
            if video_ref is not None:
                raw = video_ref.read_bytes()
                mime, _ = _upload_meta("video", raw)
                video_id = await ide_upload.upload_video(
                    self.config,
                    token,
                    account.user_id,
                    device,
                    raw,
                    mime=mime,
                    account_id=account.id,
                    transport=self.transport,
                )
                if not video_id:
                    raise RuntimeError("参考视频上传失败")
                video_duration_ms = _mp4_duration_ms(raw)
            result: Optional[dict[str, Any]] = None
            last_error = ""
            base_used = ""
            body: dict[str, Any] = {
                "prompt": prompt,
                "resolution": resolution,
                "ratio": ratio,
                "duration": duration,
                "watermark": bool(watermark),
            }
            if image_ids:
                body["image_urls"] = image_ids
            if video_id:
                body["video_urls"] = [video_id]
                if video_duration_ms > 0:
                    body["total_input_video_duration_ms"] = video_duration_ms
            async with httpx.AsyncClient(
                transport=self.transport,
                timeout=httpx.Timeout(30, read=300),
                follow_redirects=True,
            ) as client:
                for base in self._hosts():
                    try:
                        async with client.stream(
                            "POST",
                            f"{base}/api/ide/v1/tool_text_to_video_stream",
                            json=body,
                            headers=headers,
                        ) as resp:
                            if resp.status_code in _RETRY_HOST_STATUSES:
                                last_error = f"{base} HTTP {resp.status_code}"
                                continue
                            if resp.status_code != 200:
                                raw = await resp.aread()
                                raise RuntimeError(
                                    f"视频生成失败：HTTP {resp.status_code} "
                                    f"{raw[:300].decode('utf-8', 'replace')}"
                                )
                            base_used = base
                            event = ""
                            async for line in resp.aiter_lines():
                                if not line:
                                    continue
                                if line.startswith("event:"):
                                    event = line.split(":", 1)[1].strip()
                                    continue
                                if not line.startswith("data:"):
                                    continue
                                raw = line.split(":", 1)[1].strip()
                                try:
                                    data = json.loads(raw)
                                except ValueError:
                                    continue
                                if event == "heartbeat":
                                    self.store.update(
                                        job_id,
                                        progress=f"processing {int(time.time() - started)}s",
                                    )
                                elif event == "error":
                                    message = (
                                        data.get("message")
                                        or data.get("error")
                                        or "视频生成失败"
                                    )
                                    raise RuntimeError(str(message))
                                elif event == "result":
                                    result = data
                                elif event == "done":
                                    break
                            break
                    except httpx.HTTPError as exc:
                        # 已经收到结果后中途断开不再重试，避免重复生成
                        if result is not None:
                            raise
                        last_error = f"{base} {type(exc).__name__}: {exc}"
                        continue
            if result is None or not result.get("uri"):
                raise RuntimeError(f"视频生成失败：{last_error or '没有结果'}")

            uri = str(result.get("uri") or "")
            frame_uri = str(result.get("last_frame_url") or "")
            uris = [item for item in (uri, frame_uri) if item]
            resource_base = base_used or (self._hosts()[0] if self._hosts() else "")
            if not resource_base:
                raise RuntimeError("没有可用的上游地址")
            async with httpx.AsyncClient(
                transport=self.transport,
                timeout=httpx.Timeout(120),
                follow_redirects=True,
            ) as client:
                resp = await client.post(
                    f"{resource_base}/api/ide/v1/get_resource_url",
                    json={"uri_list": uris},
                    headers=headers,
                )
                if resp.status_code != 200:
                    raise RuntimeError(
                        f"获取视频地址失败：HTTP {resp.status_code} {resp.text[:200]}"
                    )
                payload = resp.json()
                url_map = payload.get("url_map") or {}
                if not url_map and isinstance(payload.get("data"), dict):
                    url_map = payload["data"].get("url_map") or {}
                video_url = url_map.get(uri) if isinstance(url_map, dict) else ""
                frame_url = url_map.get(frame_uri) if isinstance(url_map, dict) else ""
                if not video_url:
                    raise RuntimeError("视频地址为空")

                folder = self.root / "videos"
                folder.mkdir(parents=True, exist_ok=True)
                video_path = folder / f"{job_id}.mp4"
                download = await client.get(video_url)
                if download.status_code != 200 or not download.content:
                    raise RuntimeError(
                        f"视频下载失败：HTTP {download.status_code}"
                    )
                video_path.write_bytes(download.content)
                poster_path: Optional[Path] = None
                if frame_url:
                    frame = await client.get(frame_url)
                    if frame.status_code == 200 and frame.content:
                        candidate = folder / f"{job_id}_poster.jpg"
                        candidate.write_bytes(frame.content)
                        poster_path = candidate

            after_balance: Optional[float] = None
            try:
                after_balance = _balance(
                    await activity.credit_usage(
                        self.config, token, device, transport=self.transport
                    )
                )
            except Exception:  # noqa: BLE001
                logger.debug("credit snapshot after video failed", exc_info=True)
            credits = 0.0
            if before_balance is not None and after_balance is not None:
                credits = round(max(0.0, before_balance - after_balance), 4)
            billing = BILL_OBSERVED if credits > 0 else BILL_UNKNOWN
            finished = time.time()
            self.store.update(
                job_id,
                status=STATUS_SUCCEEDED,
                file_path=str(video_path),
                poster_path=str(poster_path) if poster_path else "",
                upstream_uri=uri,
                credits=credits,
                billing_type=billing,
                finished_at=now_ts(),
                progress="",
            )
            self.api_keys.add_event(
                request_id=job_id,
                api_key_id=api_key_id,
                account_id=account.id,
                model=VIDEO_MODEL,
                endpoint=VIDEO_ENDPOINT,
                status=200,
                latency_ms=int((finished - started) * 1000),
                credits=credits,
                billing_ok=credits > 0,
                billing_type=billing,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("video generation failed: %s", exc)
            self._fail(job_id, account, VIDEO_MODEL, VIDEO_ENDPOINT, started, exc)
        finally:
            self._busy.discard(account.id)
            self._drop_uploads(image_refs + ([video_ref] if video_ref else []))

    def _fail(
        self,
        job_id: str,
        account: Any,
        model: str,
        endpoint: str,
        started: float,
        exc: BaseException,
    ) -> None:
        message = str(exc)[:500] or exc.__class__.__name__
        self.store.update(
            job_id,
            status=STATUS_FAILED,
            error=message,
            billing_type=BILL_UNKNOWN,
            finished_at=now_ts(),
            progress="",
        )
        self.api_keys.add_event(
            request_id=job_id,
            account_id=account.id,
            model=model,
            endpoint=endpoint,
            status=500,
            latency_ms=int((time.time() - started) * 1000),
            error=message,
            billing_ok=False,
            billing_type=BILL_UNKNOWN,
        )
        self._busy.discard(account.id)
