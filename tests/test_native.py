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
from astrbot_plugin_native_media.archive import Archive, MediaError
from astrbot_plugin_native_media.attachments import qq_url, unpack
from astrbot_plugin_native_media.main import NativeMedia, StarTools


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
        parts = data["contents"][-1]["parts"]
        match = re.search(r"\[\[NM_[0-9a-f]+\]\]", str(parts))
        if self.req.prompt == "tool" and len(data["contents"]) == 1:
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
            request=self.req,
            run_context=ContextWrapper(context=None),
            tool_executor=SimpleNamespace(execute=self.execute),
            agent_hooks=BaseAgentRunHooks(),
            streaming=stream,
            request_max_retries=1,
        )
        async for _ in runner.step_until_done(4):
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
