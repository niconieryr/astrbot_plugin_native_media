"""Global opt-in photo memories using synthetic input and a local HTTP listener."""

import asyncio
import base64
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from google.genai import types

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot.api.message_components import Plain
from astrbot.api.web import bind_request_context
from astrbot_plugin_native_media.archive import MB, Archive, Clip, MediaError, run
from astrbot_plugin_native_media.bridge import _QUERY, Turn
from astrbot_plugin_native_media.livingmemory import endpoint
from astrbot_plugin_native_media.main import TURN, NativeMedia, StarTools
from astrbot_plugin_native_media.notes import OFFER, ToolNotes
from astrbot_plugin_native_media.photo_archive import PhotoArchive
from astrbot_plugin_native_media.photo_memory import remember
from astrbot_plugin_native_media.playback import Playback, image_blobs


def capture(view, kind, data, **extra):
    view.archive_input(
        "image/png",
        data,
        dict(
            kind=kind,
            image=len(view.current) + 1,
            mime="image/png",
            digest=hashlib.sha256(data).hexdigest(),
            **extra,
        ),
    )


class PhotoTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.archive = Archive(temp.name, {})
        self.view = Playback(self.archive, "room", "turn")
        self.photos = PhotoArchive(temp.name, 1)

    def test_single_file_per_photo_and_context_aware_dedup(self):
        capture(self.view, "input", b"test", summary="白猫", reaction="真可爱")

        def save(message, identity):
            return remember(
                self.photos,
                self.view,
                (message, identity, "小明", "汤圆"),
                {"photo_memory": True},
            )

        self.assertEqual(save("1", "a"), 1)
        self.assertEqual(save("2", "a"), 0)
        self.assertEqual(save("3", "b"), 1)
        self.assertEqual(save("1", "c"), 0)
        self.view.current[0]["kind"] = "quote"
        self.assertEqual(save("4", "c"), 0)
        self.assertEqual(len(list(self.photos.root.rglob("*.bin"))), 1)
        ticket, content, _ = self.photos.next_job()
        self.assertIn("我当时的感受：真可爱", content)
        key = content.split()[0]
        self.archive.lookup("room", self.view.current[0]["ref"]).unlink()
        self.assertEqual(PhotoArchive(self.archive.root, 1).image(key).data, b"test")
        self.photos.complete(ticket, 42)
        self.assertTrue(self.photos.next_job()[1].startswith(key))
        for invalid in ("photo_..", "photo_" + "f" * 24, "media_123", ""):
            with self.assertRaises(MediaError):
                self.photos.image(invalid)
        self.photos.path(hashlib.sha256(b"test").hexdigest()).write_bytes(b"fail")
        with self.assertRaises(MediaError):
            self.photos.image(key)

    def test_filter_and_capacity(self):
        for kind in (
            "search_grid",
            "search_web_grid",
            "review",
            "video",
            "tool",
            "search_view",
        ):
            capture(self.view, kind, kind.encode(), summary="工具图")
        capture(self.view, "input", b"missing")
        ctx = ("1", "a", "甲", "")
        self.assertFalse(remember(self.photos, self.view, ctx, {"photo_memory": True}))
        self.assertEqual(
            remember(
                self.photos, self.view, ctx, {"photo_memory": True, "photo_tools": True}
            ),
            2,
        )
        data = b"x" * (1024 * 1024)
        with self.assertRaises(MediaError):
            self.photos.save(
                Clip("", data, "image/png", ""),
                hashlib.sha256(data).hexdigest(),
                "input",
                "2",
                "a",
                "new",
            )
        self.assertEqual(len(list(self.photos.root.rglob("*.bin"))), 2)

    def test_local_only(self):
        for url in (
            "http://external.invalid:7801",
            "http://localhost@other:7801",
            "http://127.0.0.1:80/path",
            "http://user@localhost:1234",
        ):
            with self.assertRaises(ValueError):
                endpoint({"photo_api_base": url})

    def test_opt_out_reactions_and_users(self):
        capture(self.view, "quote", b"abc", summary="小猫", reaction="好乖")
        ctx = ("msg", "room", "甲", "示例")
        self.assertFalse(
            remember(
                self.photos,
                self.view,
                ctx,
                {"photo_memory": True, "photo_users": False},
            )
        )
        self.assertTrue(
            remember(
                self.photos,
                self.view,
                ctx,
                {"photo_memory": True, "photo_reactions": False},
            )
        )
        self.assertNotIn("好乖", self.photos.next_job()[1])

    def test_upgrade_retains_legacy_pending_photo_and_dedup(self):
        capture(self.view, "input", b"legacy", summary="旧照片")
        ctx = ("message", "chat", "用户", "")
        opts = {"photo_memory": True}
        self.assertTrue(remember(self.photos, self.view, ctx, opts))
        old_job = self.photos.next_job()
        with closing(sqlite3.connect(self.photos.db)) as db, db:
            db.execute("ALTER TABLE mentions DROP COLUMN caption")
        updated = PhotoArchive(self.archive.root, 1)
        self.assertEqual(updated.next_job(), old_job)
        self.assertEqual(updated.image(old_job[1].split()[0]).data, b"legacy")
        self.assertFalse(remember(updated, self.view, ctx, opts))
        updated.complete(old_job[0], 1)
        self.assertIsNone(updated.next_job())


class PhotoFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.payloads = []
        self.failure = False

        async def receive(request):
            self.assertEqual(request.headers["Authorization"], "Bearer fixture")
            self.payloads.append(await request.json())
            if self.failure:
                return web.json_response({}, status=503)
            return web.json_response({"status": "ok", "memory_id": len(self.payloads)})

        app = web.Application()
        app.router.add_post("/page/external/memories", receive)
        self.server = TestServer(app)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        await self.start()
        self.event = Mock(unified_msg_origin="fake")
        self.extra = {}
        self.event.get_extra.side_effect = self.extra.get
        self.event.set_extra.side_effect = self.extra.__setitem__
        self.event.get_sender_name.return_value = "小明"
        self.event.get_sender_id.return_value = "abc"
        self.event.message_obj.message_id = "1"
        self.event.get_messages.return_value = [Plain("这是汤圆")]
        self.provider = object()

    async def start(self, *, video=False):
        with patch.object(StarTools, "get_data_dir", return_value=self.root):
            self.plugin = NativeMedia(
                Mock(),
                {
                    "photo_memory": not video,
                    "video_memory": video,
                    "photo_api_base": str(self.server.make_url("/")),
                    "photo_api_key": "fixture",
                },
            )
        await self.plugin.initialize()
        self.addAsyncCleanup(self.plugin.terminate)

    def begin(self, scope):
        turn = Turn(scope, scope, (self.provider,))
        turn.notes = ToolNotes(self.plugin.archive, scope, True, claimed=True)
        turn.notes.playback = Playback(self.plugin.archive, scope, turn.token)
        turn.notes.playback.media_rows = turn.notes.rows
        self.plugin.bridge.active[turn.token] = turn
        self.extra.update({TURN: turn.token, OFFER: turn.notes})
        return turn.notes.playback

    async def finish(self, reason="completed"):
        await self.plugin.done(
            self.event,
            SimpleNamespace(run_end_reason=reason),
            SimpleNamespace(role="assistant"),
        )

    async def wait(self, query):
        async with asyncio.timeout(5):
            while True:
                with closing(sqlite3.connect(self.plugin.photos.db)) as db:
                    if db.execute(query).fetchone()[0]:
                        return
                await asyncio.sleep(0.02)

    async def test_upload_and_cross_chat_review_only_this_turn(self):
        for reason in ("cancelled", "error", "max_steps"):
            capture(self.begin("a"), "input", b"skip", summary="未完成")
            await self.finish(reason)
        view = self.begin("a")
        capture(view, "input", b"one", summary="白猫")
        capture(view, "input", b"two", summary="黑猫")
        await self.finish()
        await self.wait("select count(memory_id)=2 from mentions")
        self.assertEqual(len(self.payloads), 2)
        for p in self.payloads:
            self.assertEqual(p["scope"], "livingmemory:global")
            self.assertIn("这是汤圆", p["content"])
            key = p["content"].split()[0]
            expected = b"one" if "白猫" in p["content"] else b"two"
            self.assertEqual(self.plugin.photos.image(key).data, expected)
        view = self.begin("b")
        receipt = await self.plugin.review(self.event, key)
        part = types.Part.from_function_response(
            name="native_media_review", response={"content": receipt}
        )
        items = [types.UserContent(parts=[types.Part(text=receipt)])]
        items[0].parts = [part]
        token = _QUERY.set({"cid": "b"})
        try:
            with view.bind():
                clip = self.plugin.bridge.attach(self.provider, items)
                view.project(items, clip)
        finally:
            _QUERY.reset(token)
        self.assertEqual([b.data for b in image_blobs(items)], [expected])
        self.assertFalse(view.current)
        self.assertFalse(self.extra[OFFER].rows)
        history = [
            types.UserContent(parts=[types.Part(text=receipt)]),
            types.UserContent(parts=[types.Part(text="继续")]),
        ]
        view.project(history, None)
        self.assertEqual([b.data for b in image_blobs(history)], [expected])
        self.assertFalse(view.current)
        await self.finish()
        self.assertIsNone(self.plugin.photos.next_job())

    async def test_video_snapshot_survives_eviction_and_scoped_review(self):
        await self.plugin.terminate()
        await self.start(video=True)
        source = self.root / "sample.mp4"
        await run(
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:s=160x120:r=5:d=3",
            "-c:v",
            "libx264",
            str(source),
        )
        cache = self.plugin.archive
        original = await cache.load("a", source=source)
        # Archive a reduced model input, never the entire unseen original.
        clip = await cache.load("a", key=original.key, end=2)
        view = self.begin("a")
        capture(view, "input", b"skip", summary="图片已关闭")
        notes = self.extra[OFFER]
        notes.attach(clip, "input")
        view.capture([], clip)
        row = view.current[-1]
        self.assertNotEqual(row["ref"], original.key)
        row.update(summary="红色视频", reaction="好鲜艳")
        await self.finish()
        await self.wait("select count(memory_id)=1 from mentions")
        (payload,) = self.payloads
        self.assertEqual(payload["topics"], ["视频记忆"])
        content = payload["content"]
        key = content.split()[0]
        self.assertRegex(key, "^video_[a-f0-9]{24}$")
        self.assertIn("0–2 秒，总长 3 秒", content)
        self.assertIn("好鲜艳", content)
        self.assertNotIn("media_", content)
        self.assertEqual(self.plugin.photos.video_path(key).read_bytes(), clip.data)
        cache.lookup("a", original.key).unlink()
        cache.lookup("a", row["ref"]).unlink()
        await self.plugin.terminate()
        await self.start(video=True)
        view = self.begin("b")
        self.assertIn("超出范围", await self.plugin.review(self.event, key, 4))
        receipt = await self.plugin.review(self.event, key, 0, 1, 6)
        self.assertIn(key, receipt)
        part = types.Part.from_function_response(
            name="native_media_review", response={"content": receipt}
        )
        items = [types.Content(role="user", parts=[part])]
        state = _QUERY.set({"cid": "b"})
        try:
            with view.bind():
                attached = self.plugin.bridge.attach(self.provider, items)
                view.project(items, attached)
        finally:
            _QUERY.reset(state)
        self.assertEqual(attached.fps, 6)
        self.assertEqual(items[0].parts[1].inline_data.mime_type, "video/mp4")
        self.assertFalse(self.extra[OFFER].rows)
        self.assertFalse(view.current)
        await self.finish()
        self.assertIsNone(self.plugin.photos.next_job())
        self.assertEqual(len(self.payloads), 1)
        path = self.plugin.photos.video_path(key)
        path.write_bytes(b"x" * len(clip.data))
        with self.assertRaises(MediaError):
            self.plugin.photos.video_path(key)

    async def test_exclude_review_audio_missing_captions_and_disabled_types(self):
        view = self.begin("a")
        for i, (source, mime) in enumerate(
            [
                ("native_media_review", "video/mp4"),
                ("input", "audio/mpeg"),
                ("input", "video/mp4"),
                ("bili_understand", "video/mp4"),
            ]
        ):
            clip = Clip("media_" + f"{i:024x}", bytes([i]), mime, f"片段{i}")
            self.extra[OFFER].attach(clip, source)
            view.capture([], clip)
            if i != 2:
                view.current[-1]["summary"] = f"观察{i}"
        ctx = ("a", "b", "name", "")
        self.assertEqual(
            remember(self.plugin.photos, view, ctx, {"photo_memory": True}), 0
        )
        self.assertEqual(
            remember(self.plugin.photos, view, ctx, {"video_memory": True}), 1
        )
        self.assertIsNone(self.plugin.photos.next_job(True, False))
        content = self.plugin.photos.next_job(False, True)[1]
        self.assertIn("工具视频", content)
        self.assertIn("观察3", content)
        self.assertIn(
            "未启用", await self.plugin.review(self.event, content.split()[0])
        )

    async def test_dashboard_readonly_filter_and_bounded_chunks(self):
        raw = b"x" * (MB + 5)
        capture(self.begin("room"), "input", raw, summary="照片摘要")
        await self.finish()
        await self.wait("select count(memory_id)=1 from mentions")
        gallery = self.plugin.gallery
        routes = {
            path.split("/")[-1]: fn
            for call in self.plugin.context.register_web_api.call_args_list
            for path, fn, _, _ in [call.args]
        }
        self.assertEqual(set(routes), {"library", "chunk", "thumbnail", "download"})

        async def call(name, **params):
            with bind_request_context(
                SimpleNamespace(query=params, json=AsyncMock(return_value=params))
            ):
                response = await routes[name]()
                self.assertIn("no-store", response.headers["cache-control"])
                return json.loads(response.body)

        result = await call("library", q="照片摘要", kind="image")
        self.assertNotIn("这是汤圆", str(result))
        (item,) = result["data"]["items"]
        self.assertEqual(item["status"], "synced")
        self.assertEqual(gallery.listing({"kind": "video"})["total"], 0)
        self.assertEqual(gallery.listing({"scope": "recent"})["total"], 1)
        for index in (0, 1):
            res = await call("chunk", id=item["id"], index=index)
            self.assertEqual(
                base64.b64decode(res["data"]), raw[index * MB : (index + 1) * MB]
            )
        for key in ("../index.db", "image_../../private", "video_" + "1" * 24):
            self.assertEqual((await call("download", id=key))["status"], "error")
        for bad in (-1, 2, "x", 1000):
            self.assertEqual(
                (await call("chunk", id=item["id"], index=bad))["status"], "error"
            )

    async def test_retry_after_restart(self):
        self.failure = True
        capture(self.begin("a"), "input", b"one", summary="白猫")
        await self.finish()
        await self.wait("select count(*) from mentions where attempts=1 and retry>0")
        await self.plugin.terminate()
        with closing(sqlite3.connect(self.plugin.photos.db)) as db, db:
            db.execute("update mentions set retry=0")
        self.failure = False
        await self.start()
        await self.wait(
            "select count(*) from mentions where memory_id=2 and content is null"
        )
        self.assertEqual(self.payloads[0], self.payloads[1])
