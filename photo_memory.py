"""Turn confirmed Tavern captions into short searchable memories."""

import re
from datetime import datetime

from astrbot.api import logger
from astrbot.api.message_components import Plain

from .archive import MB, Clip, MediaError

SOURCES = {
    "input": "发图",
    "quote": "引用图片",
    "tool": "对话中的工具图片",
    "search_view": "搜图查看",
    "search_sent": "搜图选图",
}
MARKER = re.compile(
    r"(?:photo|video|image|media|part)_[0-9a-f]{24}|\[nm:[^\]]*\]|</?[^<>]{1,80}>",
    re.IGNORECASE,
)


def compact(text, limit):
    return " ".join(MARKER.sub("", str(text or "")).split())[:limit]


def photo_context(event, token):
    # Never collect the system prompt, injected memories or quoted transcripts.
    text = compact(
        " ".join(p.text for p in event.get_messages() if isinstance(p, Plain)), 180
    )
    name = compact(event.get_sender_name(), 32) or "用户"
    sender = event.get_sender_id()
    message = getattr(event.message_obj, "message_id", None) or token
    chat = event.unified_msg_origin
    return f"{chat}:{message}", f"{chat}:{sender}:{text}", name, text


def video_source(view, row):
    """Match a confirmed new clip to its actual sender and observed time span."""
    if not row.get("media") or row.get("mime") != "video/mp4":
        return ""
    for item in view.media_rows:
        if (
            item["number"] == row["media"]
            and item["id"] == row.get("id")
            and item["id"].startswith("media_")
            and item["source"] != "native_media_review"
        ):
            source = "会话视频" if item["source"] == "input" else "工具视频"
            span = item["label"].split("。")[0].replace("已载入", "已看")
            return f"{source}（{span}）"
    return ""


def snapshot(view, row):
    if row["kind"] != "video":
        return view.archive.image(view.scope, row["ref"])
    path = view.archive.lookup(view.scope, row["ref"])
    if not 0 < path.stat().st_size <= 32 * MB:
        raise MediaError("视频快照不可用")
    return Clip(row["ref"], path.read_bytes(), "video/mp4", "")


def remember(photos, view, context, config):
    occurrence, identity, name, text = context
    tools = config.get("photo_tools", False)
    saved = 0
    for row in view.current:
        kind = row.get("kind")
        if not row.get("ref") or not row.get("digest"):
            continue
        if kind == "video":
            if not config.get("video_memory") or not (
                source := video_source(view, row)
            ):
                continue
        else:
            if (
                not config.get("photo_memory")
                or kind not in SOURCES
                or not row.get("image")
            ):
                continue
            if not (
                config.get("photo_users", True) if kind in ("input", "quote") else tools
            ):
                continue
            source = SOURCES[kind]
        summary = compact(row.get("summary"), 350)
        if not summary:
            continue
        caption = f"{source}：{summary}"
        lines = [
            datetime.now().strftime("%Y-%m-%d %H:%M"),
            f"{name} · {caption}",
        ]
        if text:
            lines.append(f"同轮发言：{text}")
        reaction = compact(row.get("reaction"), 60)
        if config.get("photo_reactions", True) and reaction:
            lines.append(f"我当时的感受：{reaction}")
        try:
            clip = snapshot(view, row)
            saved += photos.save(
                clip,
                row["digest"],
                kind,
                occurrence,
                identity,
                " ".join(lines),
                caption,
            )
        except OSError as exc:
            logger.warning("Native Media: 媒体快照不可用 (%s)", type(exc).__name__)
        except MediaError as exc:
            logger.warning("Native Media: 跳过媒体记忆 (%s)", exc)
    return saved
