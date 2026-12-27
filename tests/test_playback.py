import tempfile
import unittest

from google.genai import types
from astrbot_plugin_native_media.archive import Archive, Clip, MediaError
from astrbot_plugin_native_media.notes import ToolNotes
from astrbot_plugin_native_media.playback import Playback, image_blobs


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.archive = Archive(tmp.name, {})
        self.view = Playback(self.archive, "room", object(), "cid")

    def test_images_age_once_per_projection_and_survive_cleanup(self):
        view = self.view
        for _ in range(2):
            view.reset(["quote"])
            view.total = 1
            blob = types.Part.from_bytes(data=b"abc", mime_type="image/png")
            view.project([types.UserContent(parts=[blob])], None)
        self.assertEqual(len(view.current), 1)
        row = dict(view.current[0], summary="月亮")
        self.assertEqual(self.archive.image("room", row["id"]).data, b"abc")
        with self.assertRaises(MediaError):
            self.archive.image("other", row["id"])
        self.assertFalse(self.archive.recent("room"))
        for age in (2, 3, 4):
            old = Playback(self.archive, "room", object(), "cid")
            token = old.placeholder(row, age)["text"]
            items = [types.UserContent(parts=[types.Part(text=token)])]
            old.project(items, None)
            self.assertEqual(len(list(image_blobs(items))), int(age < 4))
            self.assertFalse(old.current)
            if age == 4:
                self.assertIn("月亮", items[0].parts[0].text)
                self.assertFalse(old.slots)
        self.archive.lookup("room", row["id"]).unlink()
        self.assertIsNone(view.restore(dict(row, age=2)))

    def test_only_known_receipts_can_reappear_within_one_turn(self):
        view = self.view
        key = self.archive.snapshot("room", "image/png", b"data")
        view.receipts["[nm:known]"] = self.archive.image("room", key), "note"
        items = [
            types.UserContent(
                parts=[
                    types.Part(text="[nm:other]"),
                    types.Part.from_function_response(
                        name="load", response={"content": "[nm:known]"}
                    ),
                ]
            ),
            types.UserContent(parts=[types.Part(text="more")]),
        ]
        view.project(items, None)
        self.assertEqual(len(list(image_blobs(items))), 1)
        self.assertEqual(items[0].parts[0].text, "[nm:other]")
        self.assertFalse(view.current)

    def test_grid_is_only_on_wire_even_with_parallel_and_nested_images(self):
        view = self.view

        def pic(value):
            return types.Part.from_bytes(data=value, mime_type="image/png")

        grid = types.FunctionResponsePart.from_bytes(
            data=b"grid", mime_type="image/png"
        )
        part = types.Part(
            function_response=types.FunctionResponse(
                name="image_search", response={}, parts=[grid]
            )
        )
        for _ in range(2):
            view.reset(["input", "search_grid", "search_view", "search_sent"])
            view.total = 4
            items = [
                types.UserContent(
                    parts=[pic(b"user"), part, pic(b"view"), pic(b"sent")]
                )
            ]
            view.project(items, None)
            self.assertEqual(
                [p.data for p in image_blobs(items)],
                [b"user", b"grid", b"view", b"sent"],
            )
            self.assertIn("跳过搜图候选", items[-1].parts[-1].text)
        self.assertEqual([r["image"] for r in view.current], [1, 2, 3])
        self.assertEqual(
            [self.archive.image("room", r["id"]).data for r in view.current],
            [b"user", b"view", b"sent"],
        )
        self.assertEqual(len(list(self.archive.root.glob("*.bin"))), 3)

    def test_audio_segments_replay_exact_bytes_then_only_their_notes(self):
        source = self.archive.root / "source"
        source.write_bytes(b"full audio")
        key = self.archive.save(source, "room")
        clips = [
            Clip(key, source.read_bytes(), "audio/mpeg", f"{key} 音频 已载入 0–8 秒。"),
            Clip(
                key,
                b"excerpt",
                "audio/mpeg",
                f"{key} 音频 已载入 4–8 秒。",
                partial=True,
            ),
        ]
        notes = ToolNotes(self.archive, "room", True)
        view = self.view
        view.media_rows = notes.rows
        first = notes.attach(clips[0], "load")
        view.capture([], clips[0])
        second = notes.attach(clips[1], "review")
        self.assertIn("媒体1（音频 0–8 秒）", second)
        self.assertIn("媒体2（音频 4–8 秒）", second)
        self.assertEqual(first, notes.attach(clips[0], "load"))
        for _ in range(2):
            view.capture([], clips[1])
        self.assertEqual(len(view.current), 2)
        full, excerpt = view.current
        self.assertEqual(full["ref"], key)
        self.assertNotEqual(full["ref"], excerpt["ref"])
        full["summary"], excerpt["summary"] = "雨声", "雷声"
        for age in (2, 3, 4):
            replay = Playback(self.archive, "room", object(), "cid")
            parts = [
                types.Part(text=replay.placeholder(r, age)["text"])
                for r in view.current
            ]
            items = [types.UserContent(parts=parts)]
            replay.project(items, None)
            sent = items[0].parts
            blobs = [p.inline_data for p in sent if p.inline_data]
            self.assertFalse(replay.current)
            self.assertFalse(replay.receipts)
            self.assertNotIn("tool_summary", str(sent))
            if age < 4:
                self.assertEqual([b.data for b in blobs], [c.data for c in clips])
                self.assertEqual([b.mime_type for b in blobs], ["audio/mpeg"] * 2)
                self.assertFalse(any(p.video_metadata for p in sent))
            else:
                self.assertFalse(blobs)
                self.assertIn("0–8 秒", sent[0].text)
                self.assertIn("雨声", sent[0].text)
                self.assertIn("4–8 秒", sent[1].text)
                self.assertIn("雷声", sent[1].text)
        other = Playback(self.archive, "elsewhere", object(), "cid")
        self.assertIsNone(other.restore(dict(full, age=2)))
        self.archive.lookup("room", key).unlink()
        self.assertIsNone(view.restore(dict(excerpt, age=2)))

    def test_missing_clip_description_only_references_available_turn_notes(self):
        row = dict(media=1, kind="audio", age=4, summary="")
        self.assertIn(
            "整轮工具摘要", self.view.description(dict(row, turn_summary=True))
        )
        self.assertNotIn("工具摘要", self.view.description(row))
        self.assertNotIn("【媒体1】", self.view.description(row, in_brief=True))

    def test_missing_image_does_not_reassign_other_slots(self):
        self.view.reset(["input", "quote"])
        self.view.total = 2
        part = types.Part.from_bytes(data=b"abc", mime_type="image/jpeg")
        self.view.project([types.UserContent(parts=[part])], None)
        self.assertFalse(self.view.current)
