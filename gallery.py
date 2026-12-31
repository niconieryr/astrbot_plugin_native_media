"""Read-only media library behind AstrBot's authenticated plugin page bridge."""

import asyncio
import base64
import io
import re
import sqlite3
from collections import OrderedDict
from contextlib import closing
from functools import lru_cache

from astrbot.api import logger
from astrbot.api.web import file_response, json_response, request
from PIL import Image, ImageOps

from .archive import INPUT, MAX_SOURCE, MB, MediaError, run
from .photo_archive import PhotoArchive

HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
RECENT = re.compile("(image|part|media)_[0-9a-f]{24}")
PAGE = 20
EXT = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/avif": "avif",
    "audio/mpeg": "mp3",
    "audio/ogg": "ogg",
    "audio/flac": "flac",
    "audio/wav": "wav",
    "audio/mp4": "m4a",
    "audio/amr": "amr",
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/x-msvideo": "avi",
    "video/x-matroska": "mkv",
    "video/mpeg": "mpeg",
    "video/mp2t": "ts",
}


@lru_cache(maxsize=512)
def original_type(path):
    # 1.5 only recorded MIME for snapshots. Do not run ffprobe for the entire
    # cache on every listing. IDs are content-derived and never reused.
    try:
        with path.open("rb") as file:
            head = file.read(32)
    except OSError:
        return ""
    for prefix, mime in (
        (b"ID3", "audio/mpeg"),
        (b"OggS", "audio/ogg"),
        (b"fLaC", "audio/flac"),
        (b"#!AMR", "audio/amr"),
        (b"\x1aE\xdf\xa3", "video/webm" if b"webm" in head else "video/x-matroska"),
        (b"\x00\x00\x01", "video/mpeg"),
        (b"\x47", "video/mp2t"),
    ):
        if head.startswith(prefix):
            return mime
    if head.startswith(b"RIFF"):
        return "audio/wav" if head[8:12] == b"WAVE" else "video/x-msvideo"
    if head.startswith(b"\xff"):
        return "audio/mpeg"
    if head[4:8] == b"ftyp":
        return "audio/mp4" if head[8:11] == b"M4A" else "video/mp4"
    return ""


def photo_thumb(path):
    with Image.open(path, formats=["JPEG", "WEBP", "GIF", "PNG", "AVIF"]) as img:
        if img.width * img.height > 36_000_000:
            raise MediaError("图片太大，跳过缩略图。")
        img.thumbnail((480, 400))
        out = io.BytesIO()
        ImageOps.exif_transpose(img).convert("RGB").save(out, "JPEG", quality=79)
        return out.getvalue()


def block(path, index):
    with path.open("rb") as file:
        file.seek(index * MB)
        data = file.read(MB)
    if not data:
        raise MediaError("文件已失效，请刷新。")
    return base64.b64encode(data).decode("ascii")


class Gallery:
    def __init__(self, plugin):
        self.plugin = plugin
        self.cache = plugin.archive
        self.offline = None
        self.slots = asyncio.Semaphore(2)
        self.thumbs = OrderedDict()

    def register(self, name):
        for route in ("library", "thumbnail", "chunk", "download"):
            self.plugin.context.register_web_api(
                f"/{name}/{route}",
                self.handler(route),
                ["POST" if route == "library" else "GET"],
                "Native Media · " + route,
            )

    def handler(self, route):
        async def view():
            try:
                if self.plugin.bridge.closed:
                    raise MediaError("媒体库正在重载，请稍后刷新。")
                if route == "library":
                    args = await request.json()
                    if not isinstance(args, dict):
                        raise MediaError("筛选条件无效。")
                    data = await asyncio.to_thread(self.listing, args)
                else:
                    key = request.query.get("id", "")
                    path, mime = await asyncio.to_thread(self.resolve, key)
                    if route == "download":
                        return file_response(
                            path,
                            filename=f"{key}.{EXT.get(mime, 'bin')}",
                            content_type="application/octet-stream",
                            headers=HEADERS,
                        )
                    if route == "thumbnail":
                        data = await self.thumbnail(key, path, mime)
                    else:
                        index = int(request.query.get("index", "0"))
                        if not 0 <= index < MAX_SOURCE // MB or mime not in EXT:
                            raise MediaError("不支持此预览。")
                        data = await asyncio.to_thread(block, path, index)
                return json_response({"status": "ok", "data": data}, headers=HEADERS)
            except MediaError as exc:
                message = str(exc)
            except (
                OSError,
                ValueError,
                TypeError,
                OverflowError,
                KeyError,
                sqlite3.Error,
                Image.DecompressionBombError,
            ) as exc:
                logger.debug("Native Media: %s failed (%s)", route, type(exc).__name__)
                message = "媒体不可用，可能已清理。请刷新后重试。"
            return json_response(
                {"status": "error", "message": message}, headers=HEADERS
            )

        return view

    def saved(self):
        # Keep existing files visible after recording is switched off.
        store = self.plugin.photos or self.offline
        if store is None and (self.cache.root / "memories" / "index.db").is_file():
            self.offline = store = PhotoArchive(
                self.cache.root, self.plugin.config.get("photo_limit_mb", 10240)
            )
        return store

    def resolve(self, key):
        if RECENT.fullmatch(key):
            with closing(sqlite3.connect(self.cache.db)) as db:
                row = db.execute(
                    "SELECT size,mime FROM clips LEFT JOIN formats USING(id) WHERE id=?",
                    (key,),
                ).fetchone()
            path = self.cache.root / (key + ".bin")
            if (
                row
                and not path.is_symlink()
                and path.is_file()
                and 0 < path.stat().st_size == row[0] <= MAX_SOURCE
            ):
                return path, row[1] or original_type(path)
        elif store := self.saved():
            path, mime, _ = store.locate(key)
            return path, mime
        raise MediaError("文件已失效，请刷新。")

    async def thumbnail(self, key, path, mime):
        async with self.slots:
            if key in self.thumbs:
                self.thumbs.move_to_end(key)
                return self.thumbs[key]
            if mime.startswith("image/"):
                data = await asyncio.to_thread(photo_thumb, path)
            elif mime.startswith("video/"):
                data = await run(
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-threads",
                    "1",
                    *INPUT,
                    "-i",
                    str(path),
                    "-an",
                    "-sn",
                    "-dn",
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=480:400:force_original_aspect_ratio=decrease",
                    "-threads",
                    "1",
                    "-f",
                    "image2pipe",
                    "-c:v",
                    "mjpeg",
                    "pipe:1",
                    timeout=8,
                )
            else:
                raise MediaError("没有封面。")
            if not 0 < len(data) <= 256 * 1024:
                raise MediaError("没有封面。")
            value = "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")
            self.thumbs[key] = value
            if len(self.thumbs) > 80:
                self.thumbs.popitem(last=False)
            return value

    def listing(self, args):
        store = self.saved()
        with closing(sqlite3.connect(self.cache.db)) as db:
            recent, used = db.execute(
                "SELECT count(*),coalesce(sum(size),0) FROM clips"
            ).fetchone()
        saved = occupied = pending = 0
        if store:
            with closing(sqlite3.connect(store.db)) as db:
                saved, occupied = db.execute(
                    "SELECT count(*),coalesce(sum(size),0) FROM photos"
                ).fetchone()
                pending = db.execute(
                    "SELECT count(*) FROM mentions WHERE memory_id IS NULL"
                ).fetchone()[0]
        scope = args.get("scope") or ("saved" if saved or not recent else "recent")
        kind = args.get("kind", "")
        query = str(args.get("q") or "").strip().lower()[:100]
        page = max(1, int(args.get("page", 1)))
        if scope not in ("saved", "recent") or kind not in (
            "",
            "image",
            "video",
            "audio",
            "file",
        ):
            raise MediaError("筛选条件无效。")
        is_saved = scope == "saved"
        if is_saved:
            limit = (
                store.limit
                if store
                else int(self.plugin.config.get("photo_limit_mb", 10240)) * MB
            )
            sql = """SELECT id,size,mime,caption,created,memory_id,attempts
                     FROM photos p JOIN mentions m ON m.photo=p.id
                     WHERE m.rowid=(SELECT rowid FROM mentions WHERE photo=p.id
                                    ORDER BY created DESC,rowid DESC LIMIT 1)
                     ORDER BY created DESC,id"""
        else:
            limit = self.cache.number("cache_mb", 2048, 200, 16384) * MB
            sql = """SELECT id,size,mime,note,NULL,NULL,0 FROM clips
                     LEFT JOIN formats USING(id) ORDER BY clips.rowid DESC"""
        items = []
        total = 0
        if not is_saved or store:
            with closing(
                sqlite3.connect(store.db if is_saved else self.cache.db)
            ) as db:
                for key, size, mime, caption, created, mid, attempts in db.execute(sql):
                    if (
                        query
                        and query not in key
                        and query not in (caption or "").lower()
                    ):
                        continue
                    if not is_saved:
                        if not RECENT.fullmatch(key):
                            continue
                        path = self.cache.root / (key + ".bin")
                        mime = mime or original_type(path)
                    category = mime.split("/")[0] if mime in EXT else "file"
                    if kind and kind != category:
                        continue
                    total += 1
                    if (total - 1) // PAGE != page - 1:
                        continue
                    if not is_saved:
                        try:
                            created = path.stat().st_mtime
                        except OSError:
                            created = None
                    items.append(
                        {
                            "id": key,
                            "size": size,
                            "kind": category,
                            "mime": mime if mime in EXT else "",
                            "ext": EXT.get(mime, "bin"),
                            "caption": caption or "",
                            "created": created,
                            "status": (
                                "synced" if mid else "retry" if attempts else "pending"
                            )
                            if is_saved
                            else "",
                        }
                    )
        return {
            "scope": scope,
            "saved": saved,
            "recent": recent,
            "used": occupied if is_saved else used,
            "limit": limit,
            "pending": pending,
            "total": total,
            "pages": max(1, (total + PAGE - 1) // PAGE),
            "items": items,
        }
