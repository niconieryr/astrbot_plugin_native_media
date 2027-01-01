import hashlib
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
        self.view = Playback(self.archive, "room", "turn")

    def test_media_note_negotiation_and_replay(self):
        view = self.view
        notes = ToolNotes(self.archive, "room", True, playback=view)
        self.assertFalse(notes.enable_media_notes())
        notes.claimed = True
        self.assertTrue(notes.enable_media_notes())
        view.reset(["input", "search_grid", "quote"])
        view.total = 3
        item = types.UserContent(
            parts=[
                types.Part.from_bytes(data=data, mime_type="image/png")
                for data in (b"one", b"sheet", b"two")
            ]
        )
        view.project([item], None)
        prompt = item.parts[-1].text
        self.assertIn("新图片共2张", prompt)
        self.assertIn("media_notes", prompt)
        self.assertIn("recognition", prompt)
        self.assertNotIn("tool_summary", prompt)
        row = {**view.current[0], "summary": "辨认：青鸟。所见所闻：蓝色羽毛"}
        self.assertIn("青鸟", view.placeholder(row, 4)["text"])
        self.assertIn("【图像1】", view.placeholder(row, 4, True)["text"])
        ref = view.placeholder({**row, "in_media_notes": True}, 4)["text"]
        self.assertIn("media_notes", ref)
        self.assertNotIn("青鸟", ref)

    def test_structured_clip_index_is_success_only_and_falls_back_per_slot(self):
        from unittest.mock import Mock

        archive = Mock()
        for success in (False, True):
            notes = ToolNotes(archive, "room", True, claimed=True)
            notes.enable_media_notes()
            for key in ("one", "two"):
                text = notes.attach(
                    Clip(key, b"data", "video/mp4", key + " 片段"), "input"
                )
                self.assertIn("media_notes", text)
                self.assertNotIn("tool_summary", text)
            notes.rows[0].update(
                observation="辨认：山湖。所见所闻：日出", reaction="喜欢"
            )
            notes.finish("【媒体1】过时【/媒体1】【媒体2】小雨【/媒体2】", success)
            if not success:
                archive.note.assert_not_called()
                continue
            self.assertEqual(
                [c.args[2] for c in archive.note.call_args_list],
                ["辨认：山湖。所见所闻：日出", "小雨"],
            )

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
            old = Playback(self.archive, "room", "old")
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

    def test_review_caption_requires_actual_attachment_and_current_projection(self):
        from astrbot_plugin_native_media.bridge import Bridge, Turn, _QUERY

        view = self.view
        provider = object()
        bridge = Bridge(self.archive)
        self.addCleanup(bridge.close)
        notes = ToolNotes(self.archive, "room", True, claimed=True, playback=view)
        turn = Turn("room", "cid", (provider,), token=view.turn_token, notes=notes)
        bridge.active[turn.token] = turn
        ids = [self.archive.snapshot("room", "image/png", b) for b in (b"one", b"two")]
        clips = [self.archive.image("room", ref) for ref in ids]
        results = [turn.stage(clip) for clip in clips]
        markers = [result.split()[0] for result in results]
        labels = {
            marker: (clip.key, hashlib.sha256(clip.data).hexdigest(), f"caption {i}")
            for i, (marker, clip) in enumerate(zip(markers, clips, strict=True))
        }

        def message():
            return types.UserContent(
                parts=[
                    types.Part.from_function_response(
                        name="native_media_review", response={"content": result}
                    )
                    for result in results
                ]
            )

        view.review_labels.update(labels)
        item = message()
        token = _QUERY.set({"cid": "cid"})
        try:
            with view.bind():
                self.assertIs(bridge.attach(provider, [item]), clips[0])
        finally:
            _QUERY.reset(token)
        self.assertEqual(view.reviewed, {(ids[0], "caption 0"): clips[0]})
        self.assertIn("caption 0", item.parts[-1].text)
        self.assertNotIn("caption 1", item.parts[-1].text)
        self.assertEqual([p.data for p in image_blobs([item])], [b"one"])
        self.assertNotIn("caption 0", view.receipts[markers[0]][1])
        for variant in ("none", "bad_hash", "wrong_id", "renumber"):
            view.reset([])
            self.assertFalse(view.reviewed)
            if variant != "none":
                key, digest, _ = labels[markers[0]]
                view.review_labels[markers[0]] = (
                    ids[1] if variant == "wrong_id" else key,
                    "0" * 64 if variant == "bad_hash" else digest,
                    "new caption",
                )
            copy = message()
            view.keep_receipts(
                [copy, types.UserContent(parts=[types.Part(text="more")])]
            )
            self.assertEqual(bool(view.reviewed), variant == "renumber")
            self.assertEqual(
                "new caption" in copy.parts[-1].text, variant == "renumber"
            )
            self.assertNotIn("caption 0", copy.parts[-1].text)
        view.reviewed.clear()
        self.assertFalse(view.review_caption(markers[0], clips[0], "other"))
        self.assertFalse(view.reviewed)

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
            replay = Playback(self.archive, "room", "replay")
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
        other = Playback(self.archive, "elsewhere", "other")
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

    def test_image_notice_stays_pinned_and_placeholder_is_deterministic(self):
        view = self.view
        pic = types.Part.from_bytes(data=b"abc", mime_type="image/png")
        view.reset(["input"])
        view.total = 1
        step1 = [types.UserContent(parts=[pic])]
        view.project(step1, None)
        self.assertIn("本轮新图片共1张", step1[0].parts[-1].text)
        # Next tool step appends another user message without new images:
        # notice stays pinned on step1[0] so prefix bytes never mutate.
        view.reset(["input"])
        view.total = 1
        step2 = [
            types.UserContent(parts=[pic]),
            types.UserContent(parts=[types.Part(text="tool result")]),
        ]
        view.project(step2, None)
        self.assertEqual(len(step2[0].parts), 2)
        self.assertIn("本轮新图片共1张", step2[0].parts[-1].text)
        self.assertEqual(len(step2[1].parts), 1)
        row = dict(image=1, id="image_abc", ref="image_abc")
        a = Playback(self.archive, "room", "t1").placeholder(row, 2)["text"]
        b = Playback(self.archive, "room", "t2").placeholder(row, 2)["text"]
        self.assertEqual(a, b)

    def test_attach_finds_user_clip_before_context_sync(self):
        from astrbot_plugin_native_media.bridge import Bridge, Turn, _QUERY

        bridge = Bridge(self.archive)
        provider = object()
        t = Turn("room", "cid", (provider,))
        clip = Clip("media_1", b"video-bytes", "video/mp4", "media_1 有声视频 已载入")
        receipt = t.stage(clip)
        bridge.active[t.token] = t
        items = [
            types.UserContent(parts=[types.Part(text=receipt)]),
            types.ModelContent(
                parts=[
                    types.Part.from_function_call(
                        name="context", args={"query": "sync"}
                    )
                ]
            ),
            types.UserContent(
                parts=[
                    types.Part.from_function_response(
                        name="context", response={"name": "context", "content": "{}"}
                    )
                ]
            ),
        ]
        tok = _QUERY.set({"cid": "cid", "stream": True})
        try:
            attached = bridge.attach(provider, items)
        finally:
            _QUERY.reset(tok)
        self.assertIs(attached, clip)
        self.assertEqual(items[0].parts[0].text, clip.label)
        self.assertEqual(items[0].parts[1].inline_data.data, b"video-bytes")
        self.assertEqual(len(items[2].parts), 1)
