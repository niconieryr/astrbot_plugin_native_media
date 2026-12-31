"""Turn confirmed Tavern captions into short searchable memories."""

import re
from datetime import datetime

from astrbot.api import logger
from astrbot.api.message_components import Plain

from .archive import MediaError

SOURCES = {
    "input": "发图",
    "quote": "引用图片",
    "tool": "对话中的工具图片",
    "search_view": "搜图查看",
    "search_sent": "搜图选图",
}
MARKER = re.compile(
    r"(?:photo|image|media)_[0-9a-f]{24}|\[nm:[^\]]*\]|</?[^<>]{1,80}>", re.IGNORECASE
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


def remember(photos, view, context, config):
    occurrence, identity, name, text = context
    tools = config.get("photo_tools", False)
    saved = 0
    for row in view.current:
        kind = row.get("kind")
        if kind not in SOURCES or not row.get("image") or not row.get("ref"):
            continue
        if kind in ("input", "quote"):
            if not config.get("photo_users", True):
                continue
        elif not tools:
            continue
        summary = compact(row.get("summary"), 350)
        if not summary or not row.get("digest"):
            continue
        lines = [
            datetime.now().strftime("%Y-%m-%d %H:%M"),
            f"{name} · {SOURCES[kind]}：{summary}",
        ]
        if text:
            lines.append(f"同轮发言：{text}")
        reaction = compact(row.get("reaction"), 60)
        if config.get("photo_reactions", True) and reaction:
            lines.append(f"我当时的感受：{reaction}")
        try:
            clip = view.archive.image(view.scope, row["ref"])
            saved += photos.save(
                clip, row["digest"], kind, occurrence, identity, " ".join(lines)
            )
        except MediaError as exc:
            logger.warning("Native Media: 跳过图片记忆 (%s)", exc)
    return saved
