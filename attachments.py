"""Read platform attachments, never a path supplied by a prompt or tool."""

from __future__ import annotations

import asyncio
import re
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from astrbot.api.message_components import File, Forward, Node, Nodes, Reply, Video
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.quoted_message.onebot_client import OneBotClient

from .archive import MAX_SOURCE, MediaError

SUFFIXES = (
    ".mp4",
    ".mov",
    ".mkv",
    ".webm",
    ".avi",
    ".m4v",
    ".mp3",
    ".wav",
    ".m4a",
    ".flac",
    ".ogg",
)
STUB = re.compile(
    r"^\[(Video|File) Attachment(?: in quoted message)?: name .*?, path (.+)\]$"
)


def components(items, depth=0):
    if depth > 5:
        return
    for item in items[:80]:
        yield item
        for cls, key in ((Reply, "chain"), (Node, "content"), (Nodes, "nodes")):
            if isinstance(item, cls):
                yield from components(getattr(item, key, None) or [], depth + 1)


def platform_file(parts, chain):
    # Only the framework's generated attachment stubs inside the temp root qualify.
    root = Path(get_astrbot_temp_path()).resolve()
    for part in list(parts):
        match = STUB.fullmatch(getattr(part, "text", "") or "")
        if not match:
            continue
        video = match[1] == "Video"
        if not any(isinstance(item, Video if video else File) for item in chain):
            continue
        path = Path(match[2])
        if path.resolve().parent != root or not path.is_file():
            continue
        if video and not path.name.startswith("media_video_"):
            continue
        if not video and not path.name.lower().endswith(SUFFIXES):
            continue
        parts.remove(part)
        return path


def qq_url(value):
    if not isinstance(value, str):
        return False
    try:
        u = urlsplit(value)
        return (
            u.scheme in ("http", "https")
            and u.username is None
            and u.port in (None, 80, 443)
            and (u.hostname or "").endswith((".qq.com", ".qpic.cn", ".qq.com.cn"))
        )
    except ValueError:
        return False


def unpack(data, depth=0):
    if depth > 8:
        return
    if isinstance(data, list):
        for part in data[:60]:
            yield from unpack(part, depth + 1)
    elif isinstance(data, dict):
        payload = data.get("data") or data
        if not isinstance(payload, dict):
            return
        kind = data.get("type")
        if kind in ("video", "record", "audio"):
            for field in ("url", "file"):
                if qq_url(payload.get(field)):
                    yield "url", payload[field]
                    return
        if kind in ("forward", "forward_msg") and payload.get("id"):
            yield "forward", str(payload["id"])
        for field in ("message", "messages", "content", "nodes"):
            yield from unpack(payload.get(field), depth + 1)


async def forwarded(event, chain):
    client = OneBotClient(event)
    pending = []
    for comp in chain:
        if isinstance(comp, Video):
            for value in (comp.url, comp.file):
                if qq_url(value):
                    return value
        elif isinstance(comp, Forward):
            pending.append(("forward", str(comp.id)))
        elif isinstance(comp, Reply) and (
            not comp.chain
            or any(
                x in str(comp.message_str or "")
                for x in (
                    "[视频]",
                    "[转发消息]",
                    "[合并转发]",
                    "[Video]",
                    "[Forward Message]",
                )
            )
        ):
            pending.append(("reply", str(comp.id)))
    seen = set()
    while pending and len(seen) < 4:
        kind, value = pending.pop(0)
        if (kind, value) in seen:
            continue
        seen.add((kind, value))
        if kind == "reply":
            payload = await client.get_msg(value)
            if payload and str(payload.get("group_id", "")) != str(
                event.get_group_id() or ""
            ):
                continue
        else:
            payload = await client.get_forward_msg(value)
        for item, ref in unpack(payload):
            if item == "url":
                return ref
            pending.append((item, ref))
    return None


@asynccontextmanager
async def attachment(event, req):
    chain = list(components(event.message_obj.message or []))
    path = platform_file(req.extra_user_content_parts, chain)
    if path:
        if path.name.startswith("media_video_"):
            event.track_temporary_local_file(str(path))
        yield path
        return
    for comp in chain:
        if isinstance(comp, Video) and comp.path and Path(comp.path).is_file():
            # Locally constructed components must come from AstrBot's temporary store.
            candidate = Path(comp.path).resolve()
            if candidate.is_relative_to(Path(get_astrbot_temp_path()).resolve()):
                yield candidate
                return
    if not any(isinstance(x, (Reply, Forward, Video)) for x in chain):
        yield None
        return
    async with asyncio.timeout(12):
        url = await forwarded(event, chain)
    if not url:
        yield None
        return
    with tempfile.TemporaryDirectory(prefix="native-media-") as tmp:
        path = Path(tmp) / "input"
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=50)
        ) as client:
            async with client.get(url, allow_redirects=False) as response:
                if (
                    response.status != 200
                    or (response.content_length or 0) > MAX_SOURCE
                ):
                    raise MediaError("引用的媒体已失效或超过 200 MiB。")
                with path.open("wb") as out:
                    async for block in response.content.iter_chunked(256 * 1024):
                        if out.tell() + len(block) > MAX_SOURCE:
                            raise MediaError("媒体超过 200 MiB。")
                        out.write(block)
        yield path
