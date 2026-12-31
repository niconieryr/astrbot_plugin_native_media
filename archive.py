"""Session-restricted media storage and bounded FFmpeg processing."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

MB = 1024**2
MAX_SOURCE = 200 * MB


class MediaError(Exception):
    """A safe error message for the user."""


@dataclass
class Clip:
    key: str
    data: bytes
    mime: str
    label: str
    fps: float = 0
    partial: bool = False

    @property
    def playback_kind(self):
        # Use the same eligibility for tool continuations and later turns.
        return {"image": "review", "video": "video", "audio": "audio"}.get(
            self.mime.partition("/")[0]
        )


async def run(*args, timeout=90):
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
    except OSError as exc:
        raise MediaError("请检查 FFmpeg 和 FFprobe 安装。") from exc
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except BaseException as exc:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        if isinstance(exc, TimeoutError):
            raise MediaError("媒体处理超时，请选择较短的片段。") from exc
        raise
    if proc.returncode:
        raise MediaError("无法解码或转换这段媒体。")
    return out


# Never allow a playlist embedded in an attachment to read external resources.
FORMATS = "mov,matroska,webm,avi,mpeg,mpegts,mp3,wav,ogg,flac,aac,amr"
INPUT = ["-protocol_whitelist", "file", "-format_whitelist", FORMATS]


async def probe(path):
    out = await run(
        "ffprobe",
        "-v",
        "error",
        *INPUT,
        "-show_entries",
        "format=duration,format_name:stream=codec_type,codec_name",
        "-of",
        "json",
        str(path),
        timeout=15,
    )
    try:
        result = json.loads(out)
        seconds = float(result["format"]["duration"])
        streams = {s["codec_type"]: s["codec_name"] for s in result["streams"]}
        if not 0 < seconds <= 86400 or not streams.keys() & {"audio", "video"}:
            raise ValueError
        return seconds, streams, result["format"]["format_name"].split(",")[0]
    except (ValueError, TypeError, KeyError) as exc:
        raise MediaError("无法确认媒体时长或音视频轨道。") from exc


class Archive:
    def __init__(self, root, config):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.config = config
        self.db = self.root / "index.db"
        self.lock = asyncio.Lock()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS clips (
                id TEXT PRIMARY KEY, scope TEXT, size INTEGER, note TEXT DEFAULT '')""")
            db.execute("""CREATE TABLE IF NOT EXISTS formats (
                id TEXT PRIMARY KEY, mime TEXT NOT NULL)""")
            for path in self.root.glob("*.bin"):
                if not path.stem.startswith(("media_", "image_", "part_")):
                    continue
                if not db.execute(
                    "SELECT 1 FROM clips WHERE id=?", (path.stem,)
                ).fetchone():
                    path.unlink(missing_ok=True)
            self.prune(db)
            db.commit()

    def number(self, key, default, low, high):
        try:
            return max(low, min(high, float(self.config.get(key, default))))
        except (TypeError, ValueError):
            return default

    def prune(self, db):
        cap = self.number("cache_mb", 2048, 200, 16384) * MB
        total = 0
        for key, size in db.execute(
            "SELECT id,size FROM clips ORDER BY rowid DESC"
        ).fetchall():
            total += size
            if total > cap:
                (self.root / (key + ".bin")).unlink(missing_ok=True)
                db.execute("DELETE FROM clips WHERE id=?", (key,))
                db.execute("DELETE FROM formats WHERE id=?", (key,))

    def snapshot(self, scope, mime, data, original=None):
        """Keep only the actual input bytes. Reuse an unmodified original."""
        if not data or len(data) > 32 * MB:
            raise MediaError("媒体超过单次缓存上限。")
        digest = hashlib.sha256(scope.encode())
        digest.update(data)
        suffix = digest.hexdigest()[:24]
        if original and original == "media_" + suffix:
            self.lookup(scope, original)
            return original
        key = ("image_" if mime.startswith("image/") else "part_") + suffix
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            dest = self.root / (key + ".bin")
            if not dest.is_file():
                with tempfile.TemporaryDirectory(dir=self.root) as tmp:
                    source = Path(tmp) / "data"
                    source.write_bytes(data)
                    os.replace(source, dest)
            db.execute(
                "INSERT OR IGNORE INTO clips(id,scope,size) VALUES (?,?,?)",
                (key, scope, len(data)),
            )
            db.execute(
                "UPDATE clips SET rowid=(SELECT MAX(rowid)+1 FROM clips) WHERE id=?",
                (key,),
            )
            db.execute("INSERT OR REPLACE INTO formats VALUES (?,?)", (key, mime))
            self.prune(db)
        return key

    def image(self, scope, key):
        path = self.lookup(scope, key)
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute("SELECT mime FROM formats WHERE id=?", (key,)).fetchone()
        if not row or not row[0].startswith("image/"):
            raise MediaError("这张图片暂时无法重看。")
        return Clip(key, path.read_bytes(), row[0], f"{key} 图片 已载入原图。")

    def save(self, source, scope):
        if not source.is_file() or not 0 < source.stat().st_size <= MAX_SOURCE:
            raise MediaError("媒体为空或超过 200 MiB。")
        digest = hashlib.sha256(scope.encode())
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            copy = Path(tmp) / "input"
            with source.open("rb") as src, copy.open("wb") as dst:
                while block := src.read(MB):
                    digest.update(block)
                    dst.write(block)
                    if dst.tell() > MAX_SOURCE:
                        raise MediaError("媒体超过 200 MiB。")
            key = "media_" + digest.hexdigest()[:24]
            with closing(sqlite3.connect(self.db)) as db:
                path = self.root / (key + ".bin")
                os.replace(copy, path)
                db.execute(
                    "INSERT OR IGNORE INTO clips(id,scope,size) VALUES (?,?,?)",
                    (key, scope, path.stat().st_size),
                )
                db.execute(
                    "UPDATE clips SET rowid=(SELECT MAX(rowid)+1 FROM clips) WHERE id=?",
                    (key,),
                )
                self.prune(db)
                db.commit()
            return key

    def lookup(self, scope, key):
        with closing(sqlite3.connect(self.db)) as db:
            found = db.execute(
                "SELECT id FROM clips WHERE scope=? AND id=?", (scope, key)
            ).fetchone()
        if not found or not (path := self.root / (found[0] + ".bin")).is_file():
            raise MediaError("当前会话没有这段媒体，或缓存已清理。")
        return path

    def recent(self, scope):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute(
                "SELECT id,note FROM clips WHERE scope=? AND id GLOB 'media_*' ORDER BY rowid DESC LIMIT 3",
                (scope,),
            ).fetchall()

    def note(self, scope, key, note, *, partial=False):
        with closing(sqlite3.connect(self.db)) as db:
            result = db.execute(
                "UPDATE clips SET note=? WHERE scope=? AND id=? AND (? OR note='')",
                (("片段：" if partial else "") + note[:350], scope, key, not partial),
            )
            db.commit()
            if result.rowcount:
                return "saved"
            if (
                partial
                and db.execute(
                    "SELECT 1 FROM clips WHERE scope=? AND id=?", (scope, key)
                ).fetchone()
            ):
                return "kept"
            return "expired"

    async def load(
        self,
        scope,
        *,
        source=None,
        key=None,
        start=0,
        end=0,
        fps=0,
        limit=None,
        memories=None,
    ):
        if self.lock.locked():
            raise MediaError("另一段媒体正在处理中，请稍后再试。")
        async with self.lock:
            if memories is not None:
                path = await asyncio.to_thread(memories.video_path, key)
            elif source is not None:
                source = Path(source).resolve(strict=True)
                if not source.is_file() or not 0 < source.stat().st_size <= MAX_SOURCE:
                    raise MediaError("无法读取媒体或超过 200 MiB。")
                path = source
            else:
                path = self.lookup(scope, key)
            duration, streams, fmt = await probe(path)
            audio = "video" not in streams or fmt == "mp3"
            if memories is not None and audio:
                raise MediaError("长期视频缺少画面。")
            initial = source is not None
            default = self.number("default_fps", 5, 0.5, 24)
            upper = max(default, self.number("max_fps", 24, 0.5, 24))
            if not all(math.isfinite(x) for x in (start, end, fps)):
                raise MediaError("时间和帧率必须是有限数字。")
            fps = fps or default
            if not 0.5 <= fps <= upper:
                raise MediaError(f"采样帧率范围为 0.5 至 {upper:g}。")
            if initial:
                full = min(600, 3000 / fps) if not audio else 600
                end = (
                    duration
                    if duration <= full
                    else min(480, 2400 / fps if not audio else 480)
                )
            else:
                maximum = min(360, 1800 / fps) if not audio else 360
                end = min(duration, end or start + min(180, maximum))
                if end - start > maximum + 1e-6:
                    raise MediaError(f"该帧率单次最多重看 {maximum:g} 秒。")
            if not 0 <= start < end <= duration:
                raise MediaError("时间段超出范围。")
            size = int(self.number("input_mb", 16, 1, 32) * MB)
            if limit:
                size = min(size, limit)
            if initial:
                key = await asyncio.to_thread(self.save, path, scope)
                path = self.lookup(scope, key)
            full_clip = start == 0 and end == duration
            native = (audio and fmt == "mp3") or (
                fmt == "mov"
                and streams.get("video") == "h264"
                and streams.get("audio") in (None, "aac")
            )
            if full_clip and native and path.stat().st_size <= size:
                data = await asyncio.to_thread(path.read_bytes)
            else:
                data = await self.encode(path, start, end - start, fps, size, audio)
            kind = (
                "音频" if audio else ("有声视频" if "audio" in streams else "无声视频")
            )
            label = f"{key} {kind} 已载入 {start:g}–{end:g} 秒，总长 {duration:g} 秒。"
            if memories is not None:
                label = label.replace("总长", "已存片段总长")
            if not full_clip:
                label += "只看了这个片段，其他时段请用 native_media_review。"
            return Clip(
                key,
                data,
                "audio/mpeg" if audio else "video/mp4",
                label,
                0 if audio or initial else fps,
                partial=not full_clip,
            )

    async def encode(self, path, start, seconds, fps, size, audio):
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            dest = Path(tmp) / ("out.mp3" if audio else "out.mp4")
            kbps = int(size * 0.80 * 8 / seconds / 1000)
            if kbps < (36 if audio else 135):
                raise MediaError("输入上限过小，无法装下这段媒体。")
            args = [
                "-ss",
                str(start),
                *INPUT,
                "-i",
                str(path),
                "-t",
                str(seconds),
                "-map_metadata",
                "-1",
                "-sn",
                "-dn",
            ]
            if audio:
                args += [
                    "-vn",
                    "-ac",
                    "1",
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    f"{min(kbps, 128)}k",
                ]
            else:
                rate = min(1800, kbps - 48)
                args += [
                    "-vf",
                    f"fps={fps:g},scale='min(640,iw)':-2,scale=trunc(iw/2)*2:ih",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-pix_fmt",
                    "yuv420p",
                    "-threads",
                    "2",
                    "-b:v",
                    f"{rate}k",
                    "-maxrate",
                    f"{rate}k",
                    "-bufsize",
                    f"{rate * 2}k",
                    "-c:a",
                    "aac",
                    "-ac",
                    "1",
                    "-b:a",
                    "48k",
                ]
            await run(
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                *args,
                "-fs",
                str(size + MB),
                str(dest),
            )
            if not 0 < dest.stat().st_size <= size:
                raise MediaError("转码后仍超过模型输入上限。")
            return await asyncio.to_thread(dest.read_bytes)
