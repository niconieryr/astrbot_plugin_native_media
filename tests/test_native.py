"""End-to-end serialization against a local fake Gemini HTTP endpoint."""

import asyncio
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from mcp.types import CallToolResult, TextContent

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot.api.message_components import Reply, Video
from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.provider.sources.gemini_source import ProviderGoogleGenAI
from astrbot_plugin_native_media.archive import Archive, Clip, MediaError
from astrbot_plugin_native_media.attachments import qq_url, unpack
from astrbot_plugin_native_media.main import NativeMedia, StarTools
from astrbot_plugin_native_media.notes import OFFER, ToolNotes, sections


def generate(dest):
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=blue:s=128x96:r=5:d=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=660:duration=2",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(dest),
        ],
        check=True,
    )


class NativeTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.path = cls.root / "media_video_demo.mp4"
        generate(cls.path)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    async def asyncSetUp(self):
        env = patch.dict(os.environ, NO_PROXY="*", no_proxy="*")
        env.start()
        self.addCleanup(env.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.seen = []
        self.paths = []
        self.fail_at = set()
        self.fallbacks = []
        app = web.Application()
        app.router.add_post("/{tail:.*}", self.endpoint)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.provider = ProviderGoogleGenAI(
            dict(
                id="test",
                model="gemini-helium",
                key=["test"],
                api_base=str(server.make_url("/")),
                type="googlegenai_chat_completion",
                modalities=["text", "image", "audio", "tool_use", "video"],
            ),
            {},
        )
        self.orig = self.provider._prepare_conversation
        self.addAsyncCleanup(self.provider.terminate)
        self.ctx = Mock()
        self.ctx.get_config.return_value = {}
        self.ctx.get_using_provider_async = AsyncMock(return_value=self.provider)
        with patch.object(StarTools, "get_data_dir", return_value=Path(temp.name)):
            self.plugin = NativeMedia(self.ctx, {})
        await self.plugin.initialize()
        self.addAsyncCleanup(self.plugin.terminate)
        self.e = Mock(
            unified_msg_origin="test", message_obj=SimpleNamespace(message=[])
        )
        extras = {}
        self.e.get_extra.side_effect = extras.get
        self.e.set_extra.side_effect = extras.__setitem__
        self.e.get_platform_name.return_value = "aiocqhttp"
        self.req = ProviderRequest(
            prompt="demo",
            system_prompt="DEMO_PERSONA",
            contexts=[],
            conversation=SimpleNamespace(cid="demo", token_usage=0),
        )

    async def endpoint(self, request):
        data = await request.json()
        self.seen.append(data)
        self.paths.append(request.path)
        if len(self.seen) in self.fail_at:
            return web.json_response(
                {"error": {"code": 400, "message": "Simulated provider failure"}},
                status=400,
            )
        parts = data["contents"][-1]["parts"]
        match = re.search(r"\[\[NM_[0-9a-f]+\]\]", str(parts))
        if getattr(self, "plan", None):
            part = {"functionCall": {"name": self.plan.pop(0), "args": {}}}
        elif self.req.prompt == "tool" and len(data["contents"]) == 1:
            part = {"functionCall": {"name": "bili_understand", "args": {}}}
        else:
            part = {"text": "OK" + (match[0] + "demo note" if match else "")}
        result = {
            "candidates": [
                {"content": {"role": "model", "parts": [part]}, "finishReason": "STOP"}
            ]
        }
        if "streamGenerate" in request.path:
            return web.Response(
                text="data: " + json.dumps(result) + "\n\n",
                content_type="text/event-stream",
            )
        return web.json_response(result)

    async def execute(self, tool, run_context, **kwargs):
        label = await self.plugin.watch(self.e, self.path)
        yield CallToolResult(content=[TextContent(type="text", text="media\n" + label)])

    async def chat(self, stream=False):
        runner = ToolLoopAgentRunner()
        await runner.reset(
            provider=self.provider,
            fallback_providers=self.fallbacks,
            request=self.req,
            run_context=ContextWrapper(context=None),
            tool_executor=SimpleNamespace(execute=self.execute),
            agent_hooks=BaseAgentRunHooks(),
            streaming=stream,
            request_max_retries=1,
        )
        async for _ in runner.step_until_done(6):
            pass
        self.assertEqual(runner.get_final_llm_resp().completion_text, "OK")
        self.assertNotIn("AAAA", str(runner.run_context.messages))
        self.assertIn("DEMO_PERSONA", str(self.seen[-1]))

    def check_video(self):
        parts = self.seen[-1]["contents"][-1]["parts"]
        blobs = [p["inlineData"] for p in parts if "inlineData" in p]
        self.assertEqual(len(blobs), 1)
        self.assertEqual(
            base64.urlsafe_b64decode(blobs[0]["data"]), self.path.read_bytes()
        )

    async def receive(self, quoted=False):
        item = Video.fromFileSystem(str(self.path))
        self.e.message_obj.message = [Reply(id="1", chain=[item]) if quoted else item]
        with patch(
            "astrbot_plugin_native_media.attachments.get_astrbot_temp_path",
            return_value=str(self.root),
        ):
            await self.plugin.on_request(self.e, self.req)

    async def test_received(self):
        await self.receive()
        await self.chat()
        self.check_video()
        self.assertEqual(len(self.seen), 1)
        scope = self.plugin.turn(self.e).scope
        self.assertEqual(self.plugin.archive.recent(scope)[0][1], "demo note")
        await self.plugin.done(self.e, None, None)
        await self.chat()
        self.assertNotIn("inlineData", str(self.seen[-1]))
        await self.plugin.terminate()
        self.assertEqual(self.provider._prepare_conversation, self.orig)

    async def test_command_delivery(self):
        async def load():
            return await self.plugin.watch(self.e, self.path)

        self.assertTrue(await self.plugin.queue(self.e, load))
        await self.plugin.on_request(self.e, self.req)
        await self.chat()
        self.check_video()

    async def test_framework_temp_video(self):
        from astrbot.core.agent_media import append_video_attachment

        item = Video.fromFileSystem(str(self.path))
        self.e.message_obj.message = [item]
        await append_video_attachment(self.req, item)
        await self.receive()
        self.e.track_temporary_local_file.assert_called_once()
        await self.chat()
        self.check_video()
        self.assertNotIn(str(self.path), str(self.seen))

    async def test_stream_quote(self):
        await self.receive(True)
        await self.chat(True)
        self.check_video()
        self.assertNotIn("[[NM_", str(self.seen[-1]))

    async def test_shared_prompt_and_commit_after_cleanup(self):
        await self.receive()
        notes = self.e.get_extra(OFFER)
        notes.claimed = True
        notes.step = 1
        await self.chat()
        self.check_video()
        self.assertEqual(len(self.seen), 1)
        prompt = str(self.seen[-1]["contents"][-1])
        self.assertIn("【媒体1】", prompt)
        self.assertNotIn("[[NM_", prompt)
        self.assertEqual(notes.rows[0]["status"], "pending")
        await self.plugin.done(self.e, None, None)
        notes.finish("搜索结果。播放。【媒体1】蓝色画面，伴有纯音。【/媒体1】", True)
        self.assertEqual(notes.rows[0]["status"], "saved")
        self.assertEqual(
            self.plugin.archive.recent(notes.scope)[0][1], "蓝色画面，伴有纯音。"
        )
        self.assertEqual(len(self.seen), 1)

    async def test_note_slots_and_partial_review(self):
        archive = self.plugin.archive
        first = archive.save(self.path, "room")
        other = self.root / "another.bin"
        other.write_bytes(b"another sample")
        second = archive.save(other, "room")
        a = Clip(first, b"", "video/mp4", "视频 A")
        b = Clip(second, b"", "audio/mpeg", "音频 B")
        notes = ToolNotes(archive, "room", True)
        for clip in (a, a, b):
            notes.attach(clip, "input")
        self.assertEqual(len(notes.rows), 2)
        notes.finish("查询【媒体2】海声【/媒体2】其他【媒体1】帆船【/媒体1】", True)
        self.assertEqual(dict(archive.recent("room")), {first: "帆船", second: "海声"})
        self.assertEqual(archive.note("else", first, "错误"), "expired")
        self.assertEqual(archive.note("room", first, "片段", partial=True), "kept")
        for enabled, success, text, state in (
            (False, True, "【媒体1】新【/媒体1】", "off"),
            (True, False, "【媒体1】新【/媒体1】", "cancelled"),
            (True, True, "无标记", "missing"),
            (True, True, "【媒体2】错误编号【/媒体2】", "missing"),
        ):
            notes = ToolNotes(archive, "room", enabled)
            notes.attach(a, "input")
            notes.finish(text, success)
            self.assertEqual(notes.rows[0]["status"], state)
            self.assertEqual(dict(archive.recent("room"))[first], "帆船")

    def test_bad_tags_never_copy_mixed_tool_text(self):
        for bad in (
            "【媒体1】甲",
            "【媒体1】甲【/媒体2】",
            "【媒体1】 【/媒体1】",
            "【媒体1】甲【/媒体1】" * 2,
            "【媒体1】甲【媒体2】乙【/媒体2】【/媒体1】",
            "【媒体1】〔已隐藏〕【/媒体1】",
        ):
            self.assertEqual(sections(bad), {})

    async def test_tool_loop(self):
        self.req.prompt = "tool"
        self.req.func_tool = ToolSet(
            tools=[
                FunctionTool(
                    name="bili_understand",
                    description="load",
                    parameters={"type": "object", "properties": {}},
                    handler=AsyncMock(),
                )
            ]
        )
        await self.plugin.on_request(self.e, self.req)
        await self.chat()
        self.assertEqual(len(self.seen), 2)
        self.assertNotIn("inlineData", str(self.seen[0]))
        self.assertIn("functionResponse", str(self.seen[1]))
        self.check_video()

    async def test_other_conversation(self):
        await self.receive()
        self.req.conversation.cid = "other"
        await self.chat()
        self.assertNotIn("inlineData", str(self.seen[-1]))

    def add_fallbacks(self, *models):
        registry = {}
        for model in models:
            provider = ProviderGoogleGenAI(
                {**self.provider.provider_config, "id": model, "model": model}, {}
            )
            self.addAsyncCleanup(provider.terminate)
            self.fallbacks.append(provider)
            registry[model] = provider
        self.ctx.get_provider_by_id.side_effect = registry.get
        self.ctx.get_config.return_value = {
            "agent": {"config": {"model": {"fallback_provider_ids": list(models)}}}
        }

    async def test_fallback_quoted_video_and_unload(self):
        self.add_fallbacks("gemini-4-hydrogen")
        original = self.fallbacks[0]._prepare_conversation
        self.fail_at = {1}
        await self.receive(quoted=True)
        await self.chat()
        self.assertEqual(len(self.seen), 2)
        self.assertIn("gemini-4-hydrogen", self.paths[-1])
        self.check_video()
        self.assertNotIn("[nm:", str(self.seen[-1]))
        await self.plugin.terminate()
        self.assertEqual(self.fallbacks[0]._prepare_conversation, original)

    async def test_fallback_streamed_tool_video_and_review(self):
        self.add_fallbacks("gemini-4-hydrogen", "gemini-3.8-flash")
        self.fail_at = {2, 3}
        self.plan = ["bili_understand", "native_media_review"]
        self.req.func_tool = ToolSet(
            tools=[
                FunctionTool(
                    name=name,
                    description=name,
                    parameters={"type": "object", "properties": {}},
                    handler=AsyncMock(),
                )
                for name in self.plan
            ]
        )
        await self.plugin.on_request(self.e, self.req)
        notes = self.e.get_extra(OFFER)
        notes.claimed = True

        async def execute(tool, run_context, **kwargs):
            if tool.name == "bili_understand":
                result = await self.plugin.watch(self.e, self.path)
            else:
                result = await self.plugin.review(self.e, notes.rows[0]["id"], 0, 1, 4)
            yield CallToolResult(content=[TextContent(type="text", text=result)])

        self.execute = execute
        with notes.playback.bind():
            await self.chat(stream=True)
        self.assertEqual(len(self.seen), 5)
        for path, name in zip(self.paths[1:], ("helium", "hydrogen", "flash", "flash")):
            self.assertIn(name, path)
        for body, count in zip(self.seen, (0, 1, 1, 1, 2)):
            parts = [p for msg in body["contents"] for p in msg["parts"]]
            videos = [p["inlineData"] for p in parts if "inlineData" in p]
            self.assertEqual(len(videos), count)
            if videos:
                self.assertEqual(
                    base64.urlsafe_b64decode(videos[0]["data"]), self.path.read_bytes()
                )
            self.assertNotIn("[nm:", str(parts))
        self.assertEqual(len(notes.rows), 2)
        self.assertEqual(len(notes.playback.current), 2)
        self.assertIn("0–1 秒", str(self.seen[-1]))

    async def test_fallback_requires_this_turn_and_conversation(self):
        self.add_fallbacks("gemini-4-hydrogen")
        other = self.fallbacks[0]
        self.assertTrue(self.plugin.bridge.bind(other))
        configured = self.ctx.get_config.return_value
        self.ctx.get_config.return_value = {}
        await self.receive()
        self.fail_at = {1}
        await self.chat()
        self.assertNotIn("inlineData", str(self.seen[-1]))
        await self.plugin.done(self.e, None, None)
        self.ctx.get_config.return_value = configured
        self.req.extra_user_content_parts.clear()
        await self.receive()
        self.req.conversation.cid = "different"
        self.fail_at = {3}
        await self.chat()
        self.assertNotIn("inlineData", str(self.seen[-1]))

    async def test_fallback_replays_history_only_while_turn_is_active(self):
        self.add_fallbacks("gemini-4-hydrogen")
        await self.plugin.on_request(self.e, self.req)
        turn = self.plugin.turn(self.e)
        view = turn.notes.playback
        key = self.plugin.archive.save(self.path, turn.scope)
        row = {"id": key, "ref": key, "media": 1, "mime": "video/mp4", "kind": "video"}
        marker = view.placeholder(row, age=2)["text"]
        self.req.contexts = [
            {"role": "user", "content": marker},
            {"role": "assistant", "content": "seen"},
        ]
        self.fail_at = {1, 3}
        with view.bind():
            await self.chat(stream=True)
            for body in self.seen:
                self.assertNotIn(marker, str(body))
                self.assertIn("inlineData", str(body))
            await self.plugin.done(self.e, None, None)
            await self.plugin.on_request(self.e, self.req)
            await self.chat(stream=True)
            self.assertNotIn("inlineData", str(self.seen[-1]))
        self.assertEqual(len(self.seen), 4)

    async def test_review(self):
        await self.receive()
        turn = self.plugin.turn(self.e)
        key = self.plugin.archive.recent(turn.scope)[0][0]
        with self.assertRaises(MediaError):
            self.plugin.archive.lookup("other", key)
        self.assertIn("[nm:", await self.plugin.review(self.e, key, 0.25, 1.1, 12))
        self.assertNotIn("[nm:", await self.plugin.review(self.e, key, 10, 15))
        self.assertNotIn("[nm:", await self.plugin.review(self.e, key, 0, 0, 25))
        self.assertNotIn("[nm:", await self.plugin.review(self.e, "../secret"))
        self.assertNotIn("[nm:", await self.plugin.review(self.e, key, float("nan")))
        turn.created -= 700
        self.plugin.bridge.expire()
        self.assertIsNone(self.plugin.turn(self.e))

    async def test_streamed_audio_survives_search_and_partial_review(self):
        audio = self.root / "tone.mp3"
        await asyncio.to_thread(
            subprocess.run,
            ["ffmpeg", "-v", "error", "-y", "-i", str(self.path), "-vn", str(audio)],
            check=True,
        )
        self.plan = ["load_audio", "search", "review_audio", "search"]
        self.req.func_tool = ToolSet(
            tools=[
                FunctionTool(
                    name=name,
                    description=name,
                    parameters={"type": "object", "properties": {}},
                    handler=AsyncMock(),
                )
                for name in dict.fromkeys(self.plan)
            ]
        )
        await self.plugin.on_request(self.e, self.req)
        notes = self.e.get_extra(OFFER)
        notes.claimed = True

        async def execute(tool, run_context, **kwargs):
            notes.step = len(self.seen) + 1
            if tool.name == "load_audio":
                result = await self.plugin.watch(self.e, audio)
            elif tool.name == "review_audio":
                result = await self.plugin.review(self.e, notes.rows[0]["id"], 1, 1.8)
            else:
                result = "search result"
            yield CallToolResult(content=[TextContent(type="text", text=result)])

        self.execute = execute
        with notes.playback.bind():
            await self.chat(stream=True)
        self.assertEqual(len(self.seen), 5)
        for before, after in ((1, 2), (3, 4)):
            previous = self.seen[before]["contents"]
            self.assertTrue(self.seen[after]["contents"][: len(previous)] == previous)
        for request, count in zip(self.seen, (0, 1, 1, 2, 2)):
            parts = [p for c in request["contents"] for p in c["parts"]]
            blobs = [p["inlineData"] for p in parts if "inlineData" in p]
            self.assertEqual(len(blobs), count)
            if blobs:
                self.assertEqual(
                    base64.urlsafe_b64decode(blobs[0]["data"]), audio.read_bytes()
                )
            self.assertTrue(
                all(
                    b.get("mimeType", b.get("mime_type")) == "audio/mpeg" for b in blobs
                )
            )
            self.assertNotIn("[nm:", str(parts))
            for n in range(1, count + 1):
                self.assertEqual(str(parts).count(f"本段为媒体{n}。"), 1)
                self.assertIn(f"【媒体{n}】", str(parts))
        self.assertIn("1–1.8 秒", str(self.seen[-1]))
        self.assertEqual(
            [r["kind"] for r in notes.playback.current], ["audio", "audio"]
        )
        self.assertEqual([r["step"] for r in notes.rows], [2, 4])
        self.assertEqual(notes.rows[0]["id"], notes.rows[1]["id"])
        notes.finish(
            "搜索完成【媒体1】全程纯音【/媒体1】【媒体2】片段仍为纯音【/媒体2】", True
        )
        self.assertEqual([r["status"] for r in notes.rows], ["saved", "kept"])
        self.assertEqual(self.plugin.archive.recent(notes.scope)[0][1], "全程纯音")
        await self.plugin.done(self.e, None, None)
        self.assertFalse(notes.playback.receipts)

    async def test_audio(self):
        audio = self.root / "sound.mp3"
        await asyncio.to_thread(
            subprocess.run,
            ["ffmpeg", "-v", "error", "-y", "-i", str(self.path), "-vn", str(audio)],
            check=True,
        )
        clip = await self.plugin.archive.load("a", source=audio)
        self.assertEqual(clip.mime, "audio/mpeg")
        self.assertEqual(clip.data, audio.read_bytes())
        archive = Archive(self.plugin.archive.root, {})
        self.assertEqual(archive.lookup("a", clip.key).read_bytes(), audio.read_bytes())

    async def test_incompatible(self):
        self.assertFalse(
            self.plugin.bridge.bind(
                SimpleNamespace(provider_config={"type": "unknown"})
            )
        )
        self.assertFalse(
            self.plugin.bridge.bind(
                SimpleNamespace(provider_config=self.provider.provider_config)
            )
        )
        self.plugin.config["groups"] = "restricted"
        await self.receive()
        self.assertIsNone(self.plugin.turn(self.e))

    def test_forward(self):
        url = "https://example.qq.com/test"
        self.assertEqual(
            list(
                unpack(
                    {
                        "messages": [
                            {"content": [{"type": "video", "data": {"url": url}}]}
                        ]
                    }
                )
            ),
            [("url", url)],
        )
        for invalid in (
            "file:///path",
            "https://example.qq.com.invalid/path",
            "https://localhost",
            "http://127.0.0.1",
        ):
            self.assertFalse(qq_url(invalid))
