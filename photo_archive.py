"""Durable image snapshots and a transactional outbox for global memories."""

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

    def path(self, digest):
        return self.root / "images" / digest[:2] / (digest + ".bin")

    def save(self, clip, digest, kind, occurrence, context, description):
        """One file per image. Preserve distinct senders and later conversations."""
        if (
            not clip.data
            or len(clip.data) > 32 * MB
            or hashlib.sha256(clip.data).hexdigest() != digest
        ):
            raise MediaError("图片快照校验失败")
        ticket = hashlib.sha256(f"{digest}:{occurrence}".encode()).hexdigest()
        context = hashlib.sha256(context.encode()).hexdigest()
        now = time.time()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT id FROM photos WHERE digest=?", (digest,)
            ).fetchone()
            dest = self.path(digest)
            if not row:
                total = db.execute(
                    "SELECT COALESCE(SUM(size),0) FROM photos"
                ).fetchone()[0]
                if total + len(clip.data) > self.limit:
                    raise MediaError("长期图片空间已满，已暂停保存新图，请调整容量")
                key = "photo_" + secrets.token_hex(12)
                db.execute(
                    "INSERT INTO photos VALUES(?,?,?,?)",
                    (key, digest, clip.mime, len(clip.data)),
                )
            else:
                key = row[0]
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
                """INSERT OR IGNORE INTO mentions(ticket,photo,context,created,content)
                   VALUES(?,?,?,?,?)""",
                (ticket, key, context, now, f"{key} 图片记忆 {description}"),
            )
            return result.rowcount == 1

    def image(self, key):
        if not re.fullmatch("photo_[0-9a-f]{24}", key):
            raise MediaError("请使用图片记忆中的完整 photo_ 编号。")
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute(
                "SELECT digest,mime,size FROM photos WHERE id=?", (key,)
            ).fetchone()
        if not row:
            raise MediaError("找不到这条图片记忆。")
        digest, mime, size = row
        path = self.path(digest)
        if not path.is_file() or not 0 < path.stat().st_size == size <= 32 * MB:
            raise MediaError("长期图片文件不可用。")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise MediaError("长期图片校验失败。")
        return Clip(key, data, mime, f"{key} 已载入长期记忆的图片快照，仅供本轮核对。")

    def next_job(self):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute(
                """SELECT ticket,content,attempts FROM mentions
                   WHERE memory_id IS NULL AND retry<=? ORDER BY retry,created LIMIT 1""",
                (time.time(),),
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
