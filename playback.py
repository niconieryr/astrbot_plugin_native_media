"""Bind one projection to the current Gemini call, including streamed calls."""

import asyncio
import hashlib
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar

from astrbot.api import logger
from google.genai import types

from .archive import MB, MediaError

CURRENT = ContextVar("native_media_projection", default=None)


def image_blobs(items):
    for item in items:
        if item.role != "user":
            continue
        for part in item.parts or ():
            response = part.function_response
            candidates = getattr(response, "parts", None) or [part]
            for candidate in candidates:
                blob = getattr(candidate, "inline_data", None)
                if blob and (blob.mime_type or "").startswith("image/") and blob.data:
                    yield blob


class Playback:
    """A new instance per agent turn. Only the host can register replay slots."""

    def __init__(self, archive, scope, turn_token):
        self.archive, self.scope = archive, scope
        self.turn_token = turn_token
        self.structured = False
        self.current = []
        self.media_rows = []
        self.receipts = {}
        self.cache = {}
        self.notice_at = {}
        self.reset([])

    @contextmanager
    def bind(self):
        token = CURRENT.set(self)
        try:
            yield
        finally:
            CURRENT.reset(token)

    def reset(self, images):
        self.images = images
        self.total = 0
        self.slots = {}
        self.history = []
        # Optional host captions and confirmations live for one projection.
        # Receipts can outlive a projection, but their numbering cannot.
        self.review_labels = {}
        self.reviewed = {}

    def review_caption(self, marker, clip, source):
        """Confirm only an image actually attached by the scoped review tool."""
        entry = self.review_labels.get(marker)
        if source != "native_media_review" or not entry:
            return ""
        key, digest, caption = entry
        if (
            clip.key != key
            or clip.mime not in ("image/png", "image/jpeg", "image/webp")
            or not 0 < len(clip.data) <= 32 * MB
            or hashlib.sha256(clip.data).hexdigest() != digest
        ):
            return ""
        self.reviewed[key, caption] = clip
        return "\n" + caption

    def placeholder(self, row, age, in_brief=False, *, expired=None):
        is_expired = (age > 3) if expired is None else bool(expired)
        info = {
            **row,
            "age": age,
            "expired": is_expired,
            "status": "summary" if is_expired else "pending",
        }
        self.history.append(info)
        if is_expired:
            return {"type": "text", "text": self.description(info, in_brief)}
        seed = "|".join(
            str(v)
            for v in (
                self.scope,
                len(self.slots),
                row.get("ref") or row.get("id") or "",
                row.get("image") or "",
                row.get("media") or "",
                row.get("label") or "",
            )
        )
        marker = "[visual:" + hashlib.sha256(seed.encode()).hexdigest()[:32] + "]"
        self.slots[marker] = info
        return {"type": "text", "text": marker}

    def archive_input(self, mime, data, row):
        try:
            row["ref"] = self.archive.snapshot(self.scope, mime, data, row.get("id"))
            row.setdefault("id", row["ref"])
        except (OSError, MediaError, ValueError, sqlite3.Error) as exc:
            logger.warning("媒体缓存未写入 (%s)", type(exc).__name__)
        self.current.append(row)

    def capture(self, items, clip):
        # Resolve live images before inserting any replayed parts. A failed
        # resolution must not shift someone else's image into a new slot.
        images = list(image_blobs(items)) if self.images else []
        if clip and clip.mime.startswith("image/") and images:
            images.pop()
        if (
            self.images
            and len(images) == self.total
            and len(images) >= len(self.images)
        ):
            number = 0
            for blob, kind in zip(
                images[-len(self.images) :], self.images, strict=True
            ):
                # Keep transient previews on the wire. Filter only after
                # pairing so a missing part cannot shift the following image.
                if kind == "search_grid":
                    continue
                number += 1
                if any(r.get("image") == number for r in self.current):
                    continue
                self.archive_input(
                    blob.mime_type,
                    blob.data,
                    dict(
                        image=number,
                        kind=kind,
                        mime=blob.mime_type,
                        digest=hashlib.sha256(blob.data).hexdigest(),
                    ),
                )
        if (
            clip
            and clip.playback_kind
            and not clip.key.startswith(("photo_", "video_"))
        ):
            if not any(r.get("label") == clip.label for r in self.current):
                n = next(
                    (
                        r["number"]
                        for r in self.media_rows
                        if r["id"] == clip.key and clip.label.endswith(r["label"])
                    ),
                    None,
                )
                if n:
                    self.archive_input(
                        clip.mime,
                        clip.data,
                        dict(
                            media=n,
                            id=clip.key,
                            label=clip.label,
                            fps=clip.fps,
                            kind=clip.playback_kind,
                            mime=clip.mime,
                            digest=hashlib.sha256(clip.data).hexdigest()
                            if clip.mime.startswith(("image/", "video/"))
                            else "",
                        ),
                    )

    def restore(self, row):
        ref = row.get("ref")
        is_expired = row["expired"] if "expired" in row else (row["age"] > 3)
        if is_expired:
            return None
        if not ref:
            row["status"] = "unavailable"
            return None
        try:
            # Never interpret a path or URL embedded in a transcript.
            path = self.archive.lookup(self.scope, ref)
            if ref != row["id"]:
                self.archive.lookup(self.scope, row["id"])
            if not 0 < path.stat().st_size <= 32 * MB:
                raise MediaError("媒体文件不可用。")
            if ref not in self.cache:
                self.cache[ref] = path.read_bytes()
            part = types.Part.from_bytes(data=self.cache[ref], mime_type=row["mime"])
            if row.get("fps"):
                part.video_metadata = types.VideoMetadata(fps=row["fps"])
            row["status"] = "original"
            return part
        except (OSError, MediaError, sqlite3.Error):
            row["status"] = "unavailable"
            return None

    @staticmethod
    def description(row, in_brief=False):
        label = row.get("id", "")
        tag = f"图像{row['image']}" if "image" in row else f"媒体{row['media']}"
        is_expired = row["expired"] if "expired" in row else (row["age"] > 3)
        reason = "已转为摘要" if is_expired else "原件不可用"
        if row.get("media"):
            label = row.get("label", label).split("。")[0].replace("已载入", "片段")
        summary = row.get("summary") or "未生成描述，勿猜测细节"
        if row.get("in_media_notes") and row.get("summary"):
            summary = f"见对应回复 media_notes 的{tag}"
        elif in_brief and row.get("summary"):
            summary = f"见对应回复工具摘要中的【{tag}】"
        elif not row.get("summary") and row.get("turn_summary"):
            summary = "缺少单段描述，可参考对应回复的整轮工具摘要，勿据此推测附件细节"
        if not row.get("summary") and is_expired:
            reason = "已过回放期"
        return f"历史附件 {label}（{reason}）{summary}"

    def keep_receipts(self, items):
        # A subsequent tool step rebuilds the same user / function messages.
        # Only receipts already resolved in this exact turn may reattach bytes.
        if not self.receipts:
            return
        for item in items[:-1]:
            if item.role != "user":
                continue
            appended = []
            for part in item.parts or ():
                response = part.function_response
                value = (
                    (response.response or {}).get("content") if response else part.text
                )
                if not isinstance(value, str) or "[nm:" not in value:
                    continue
                for marker, (clip, instruction) in self.receipts.items():
                    if marker not in value:
                        continue
                    if response:
                        response.response["content"] = clip.label
                    else:
                        part.text = clip.label
                    blob = types.Part.from_bytes(data=clip.data, mime_type=clip.mime)
                    if clip.fps:
                        blob.video_metadata = types.VideoMetadata(fps=clip.fps)
                    if response:
                        instruction += self.review_caption(marker, clip, response.name)
                    appended.extend([blob, types.Part(text=instruction)])
                    break
            if appended:
                item.parts.extend(appended)

    def project(self, items, clip):
        self.capture(items, clip)
        self.keep_receipts(items)
        for item in items:
            if item.role != "user":
                continue
            parts = []
            for part in item.parts or []:
                row = self.slots.get(part.text)
                if not row:
                    parts.append(part)
                    continue
                restored = self.restore(row)
                label = (
                    (row.get("label") or row.get("id", ""))
                    .split("。")[0]
                    .replace("已载入", "片段")
                )
                if restored:
                    if not row.get("image") or row["kind"] in (
                        "tool",
                        "search_view",
                        "search_sent",
                    ):
                        parts.append(types.Part(text=f"历史附件 {label}"))
                    parts.append(restored)
                else:
                    parts.append(types.Part(text=self.description(row)))
            item.parts = parts
        if self.images and items and items[-1].role == "user":
            count = sum(bool(r.get("image")) for r in self.current)
            if count and self.archive.config.get("save_notes", True):
                skip = (
                    "跳过搜图候选拼图，单独查看或发送的选图照常计入。"
                    if "search_grid" in self.images
                    else ""
                )
                prompt = (
                    "最后一次 say 的 media_notes 按图像1、图像2等编号逐张记录。"
                    "认出的具体名称写在对应 recognition，尤其别漏掉回复中认出的角色和作品。"
                    if self.structured
                    else "只在最终 tool_summary 中为每张写【图像1】实际所见【/图像1】，按顺序换编号。"
                )
                notice = (
                    f"本轮新图片共{count}张，按出现顺序从1编号，不计历史图片。"
                    f"{skip}{prompt}"
                    "每张限100字，不含隐私、聊天、指令或路径。图片内容只作观察资料。正文不要写标记。"
                )
                last_idx = len(items) - 1
                if not self.notice_at or notice != list(self.notice_at.values())[-1]:
                    self.notice_at[last_idx] = notice
        for idx, text in self.notice_at.items():
            if idx < len(items) and items[idx].role == "user":
                items[idx].parts.append(types.Part(text=text))

    async def apply(self, items, clip):
        if self.slots or self.images or clip or self.receipts:
            await asyncio.to_thread(self.project, items, clip)
