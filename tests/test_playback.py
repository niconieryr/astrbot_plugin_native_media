import tempfile
import unittest

from google.genai import types
from astrbot_plugin_native_media.archive import Archive, MediaError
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

    def test_missing_image_does_not_reassign_other_slots(self):
        self.view.reset(["input", "quote"])
        self.view.total = 2
        part = types.Part.from_bytes(data=b"abc", mime_type="image/jpeg")
        self.view.project([types.UserContent(parts=[part])], None)
        self.assertFalse(self.view.current)
