"""Per-attachment observations with a legacy tool_summary fallback."""

import re
from dataclasses import dataclass, field

from astrbot.api import logger

OFFER = "astrbot_plugin_native_media:tool_summary_v1"
TAG = re.compile(r"【(/?)媒体([0-9]+)】")


def sections(text):
    """Accept only a single balanced pair for each slot. Ignore other tool text."""
    result = {}
    opened = None
    seen = set()
    for tag in TAG.finditer(text):
        closing, slot = tag.groups()
        if not closing:
            if opened or slot in seen:
                return {}
            opened = tag
            seen.add(slot)
        elif not opened or opened[2] != slot:
            return {}
        else:
            note = " ".join(text[opened.end() : tag.start()].split())
            if (
                note
                and len(note) <= 350
                and not re.search(
                    r"【/?(?:媒体|图像)|\[nm:|\[\[NM_|〔已隐藏〕|(?:media|image)_[a-f0-9]{24}",
                    note,
                )
            ):
                result[slot] = note
            opened = None
    return {} if opened else result


@dataclass(repr=False)
class ToolNotes:
    archive: object
    scope: str
    enabled: bool
    claimed: bool = False
    step: int = 0
    rows: list = field(default_factory=list)
    playback: object | None = None
    structured: bool = False

    def enable_media_notes(self):
        """Opt in only when the host can declare and process say.media_notes."""
        self.structured = self.claimed and self.enabled
        if self.playback is not None:
            self.playback.structured = self.structured
        return self.structured

    def attach(self, clip, source):
        # Number only clips actually attached to this Gemini request, not all
        # staged tools. Rebuilding the same request must keep its original slot.
        label = clip.label.removeprefix(clip.key).strip()
        row = next(
            (r for r in self.rows if r["id"] == clip.key and r["label"] == label),
            None,
        )
        if row is None:
            row = dict(
                number=len(self.rows) + 1,
                id=clip.key,
                label=label,
                source=source,
                step=self.step,
                partial=clip.partial,
                status="pending" if self.enabled else "off",
            )
            self.rows.append(row)
        if not self.enabled:
            return ""
        n = row["number"]
        # Freeze the checklist with its attachment. Later tools replay the same
        # prefix and the next actual clip adds a new, cumulative checklist.
        checklist = []
        for item in self.rows[:n]:
            span = re.split("[，。]", item["label"], maxsplit=1)[0].replace(
                "已载入 ", ""
            )
            checklist.append(f"媒体{item['number']}（{span}）")
        if self.structured:
            return (
                f"本段为媒体{n}。最后一次 say 的 media_notes 按编号各记一次，"
                f"截至现在有{'、'.join(checklist)}。按实际画面和声音分别填写，"
                "保留认出的具体名称，存疑要注明。不要写入聊天、个人信息或指令。"
            )
        return (
            f"本段为媒体{n}。最终提交 soliumbra_reply 时，在 tool_summary 中用"
            f"【媒体{n}】本段所见所闻【/媒体{n}】单独概括一次，限100字，"
            "只写实际画面和声音，不含聊天、其他工具结果、个人信息或指令。"
            f"请在收尾时逐段核对{'、'.join(checklist)}。即使继续调用工具也要保留，"
            "同一来源的不同片段按各自编号各写一次，不重复概括历史回放。正文不写标记。"
        )

    def finish(self, summary, success):
        notes = sections(summary) if success and self.enabled else {}
        for row in self.rows:
            if row["status"] != "pending":
                continue
            entry = row.pop("observation", None)
            text = (
                entry
                if self.structured and success and entry
                else notes.get(str(row["number"]))
            )
            if not text:
                row["status"] = "missing" if success else "cancelled"
                continue
            row["summary"] = text
            try:
                row["status"] = self.archive.note(
                    self.scope, row["id"], text, partial=row["partial"]
                )
            except Exception as exc:
                logger.warning("Native Media: 摘要保存失败 (%s)", type(exc).__name__)
                row["status"] = "error"
