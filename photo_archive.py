"""Durable media snapshots and a transactional outbox for global memories.

Keep the 1.5 photos table and column names so old IDs and pending jobs survive.
"""

import hashlib
import os
import re
import secrets
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

from .archive import MB, Clip, MediaError


class PhotoArchive:
    def __init__(self, root, limit_mb):
        self.root = Path(root) / "memories"
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = self.root / "index.db"
        self.limit = max(1, int(limit_mb)) * MB
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS photos (
                    id TEXT PRIMARY KEY, digest TEXT UNIQUE NOT NULL,
                    mime TEXT NOT NULL, size INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mentions (
                    ticket TEXT PRIMARY KEY, photo TEXT NOT NULL,
                    context TEXT NOT NULL, created REAL NOT NULL,
                    content TEXT, memory_id INTEGER,
                    attempts INTEGER NOT NULL DEFAULT 0, retry REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS pending ON mentions(retry, created)
                    WHERE memory_id IS NULL;
                CREATE INDEX IF NOT EXISTS recent ON mentions(photo, context, created);
            """)
            if "caption" not in {
                row[1] for row in db.execute("PRAGMA table_info(mentions)")
            }:
                db.execute(
                    "ALTER TABLE mentions ADD COLUMN caption TEXT NOT NULL DEFAULT ''"
                )
            db.execute("CREATE INDEX IF NOT EXISTS timeline ON mentions(photo,created)")
            db.commit()

    def path(self, digest, video=False):
        if not re.fullmatch("[0-9a-f]{64}", digest):
            raise MediaError("媒体索引无效。")
        return (
            self.root
            / ("videos" if video else "images")
            / digest[:2]
            / (digest + ".bin")
        )

    def save(self, clip, digest, kind, occurrence, context, description, caption=""):
        """One file per snapshot. Preserve distinct senders and later conversations."""
        video = kind == "video"
        if (
            not clip.data
            or not (
                clip.mime == "video/mp4" if video else clip.mime.startswith("image/")
            )
            or len(clip.data) > 32 * MB
            or hashlib.sha256(clip.data).hexdigest() != digest
        ):
            raise MediaError("媒体快照校验失败")
        ticket = hashlib.sha256(f"{digest}:{occurrence}".encode()).hexdigest()
        context = hashlib.sha256(context.encode()).hexdigest()
        now = time.time()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT id FROM photos WHERE digest=?", (digest,)
            ).fetchone()
            dest = self.path(digest, video)
            if not row:
                total = db.execute(
                    "SELECT COALESCE(SUM(size),0) FROM photos"
                ).fetchone()[0]
                if total + len(clip.data) > self.limit:
                    raise MediaError("长期媒体空间已满，已暂停新增，请调整容量")
                key = ("video_" if video else "photo_") + secrets.token_hex(12)
                db.execute(
                    "INSERT INTO photos VALUES(?,?,?,?)",
                    (key, digest, clip.mime, len(clip.data)),
                )
            else:
                key = row[0]
                if key.startswith("video_") != video:
                    raise MediaError("媒体类型与索引不一致。")
            if not dest.is_file():
                dest.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
                    path = Path(tmp) / "snapshot"
                    path.write_bytes(clip.data)
                    os.replace(path, dest)
            if row and (
                kind == "quote"
                or db.execute(
                    "SELECT 1 FROM mentions WHERE photo=? AND context=? AND created>=? LIMIT 1",
                    (key, context, now - 3600),
                ).fetchone()
            ):
                return False
            result = db.execute(
                """INSERT OR IGNORE INTO mentions(ticket,photo,context,created,content,caption)
                   VALUES(?,?,?,?,?,?)""",
                (
                    ticket,
                    key,
                    context,
                    now,
                    f"{key} {'视频' if video else '图片'}记忆 {description}",
                    caption,
                ),
            )
            return result.rowcount == 1

    def locate(self, key):
        if not re.fullmatch("(?:photo|video)_[0-9a-f]{24}", key):
            raise MediaError("请使用记忆中的完整媒体编号。")
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute(
                "SELECT digest,mime,size FROM photos WHERE id=?", (key,)
            ).fetchone()
        if not row:
            raise MediaError("找不到这条媒体记忆。")
        digest, mime, size = row
        video = key.startswith("video_")
        path = self.path(digest, video)
        if not (mime == "video/mp4" if video else mime.startswith("image/")):
            raise MediaError("媒体类型与索引不一致。")
        if (
            path.is_symlink()
            or not path.is_file()
            or not 0 < path.stat().st_size == size <= 32 * MB
        ):
            raise MediaError("长期媒体文件不可用。")
        return path, mime, digest

    def video_path(self, key):
        if not key.startswith("video_"):
            raise MediaError("请使用视频记忆中的完整 video_ 编号。")
        path, _, digest = self.locate(key)
        with path.open("rb") as src:
            if hashlib.file_digest(src, "sha256").hexdigest() != digest:
                raise MediaError("长期视频校验失败。")
        return path

    def image(self, key):
        if not key.startswith("photo_"):
            raise MediaError("请使用图片记忆中的完整 photo_ 编号。")
        path, mime, digest = self.locate(key)
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise MediaError("长期图片校验失败。")
        return Clip(key, data, mime, f"{key} 已载入长期记忆的图片快照，仅供本轮核对。")

    def next_job(self, photos=True, videos=True):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute(
                """SELECT ticket,content,attempts FROM mentions
                   WHERE memory_id IS NULL AND retry<=?
                   AND ((? AND photo GLOB 'photo_*') OR (? AND photo GLOB 'video_*'))
                   ORDER BY retry,created LIMIT 1""",
                (time.time(), photos, videos),
            ).fetchone()

    def complete(self, ticket, memory_id):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(
                "UPDATE mentions SET memory_id=?,content=NULL WHERE ticket=?",
                (memory_id, ticket),
            )

    def retry(self, ticket, attempts):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(
                "UPDATE mentions SET attempts=attempts+1,retry=? WHERE ticket=?",
                (time.time() + min(3600, 15 * 2 ** min(8, attempts)), ticket),
            )
