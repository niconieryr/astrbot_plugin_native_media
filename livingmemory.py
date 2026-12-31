"""LivingMemory's local HTTP write interface. Never transmit media bytes."""

import asyncio
import sqlite3
from urllib.parse import urlsplit

import aiohttp
from astrbot.api import logger


def endpoint(config):
    base = config.get("photo_api_base", "http://127.0.0.1:7801").strip().rstrip("/")
    url = urlsplit(base)
    if (
        url.scheme != "http"
        or url.hostname not in ("127.0.0.1", "localhost", "::1")
        or url.username is not None
        or url.path
        or url.query
        or url.fragment
        or not url.port
    ):
        raise ValueError("请使用本机 LivingMemory 监听地址和端口")
    host = "[::1]" if url.hostname == "::1" else "127.0.0.1"
    return f"http://{host}:{url.port}/page/external/memories"


class WriteRejected(Exception):
    """Only a status code, never response text or credentials."""


class MemoryWriter:
    def __init__(self, archive, config):
        self.archive = archive
        self.photos = bool(config.get("photo_memory"))
        self.videos = bool(config.get("video_memory"))
        self.url = endpoint(config)
        self.token = config.get("photo_api_key", "").strip()
        if not self.token:
            raise ValueError("未设置 LivingMemory 写入凭据")
        self.importance = min(1.0, max(0.0, float(config.get("photo_importance", 0.4))))
        self.wake = asyncio.Event()

    async def send(self, client, ticket, content):
        payload = {
            "content": content,
            "topics": ["视频记忆" if content.startswith("video_") else "图片记忆"],
            "importance": self.importance,
            "scope": "livingmemory:global",
            "source": "native_media",
            "idempotency_key": "native_media:" + ticket,
        }
        async with client.post(
            self.url,
            headers={"Authorization": "Bearer " + self.token},
            json=payload,
            allow_redirects=False,
        ) as response:
            if response.status != 200:
                raise WriteRejected(f"HTTP {response.status}")
            result = await response.json()
            if (
                not isinstance(result, dict)
                or result.get("status") != "ok"
                or type(result.get("memory_id")) is not int
                or result["memory_id"] < 1
            ):
                raise WriteRejected("invalid LivingMemory result")
            return result["memory_id"]

    async def run(self):
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=60), trust_env=False
        ) as client:
            while True:
                self.wake.clear()
                try:
                    job = await asyncio.to_thread(
                        self.archive.next_job, self.photos, self.videos
                    )
                    if job:
                        ticket, content, attempts = job
                        try:
                            mid = await self.send(client, ticket, content)
                        except (
                            aiohttp.ClientError,
                            OSError,
                            TimeoutError,
                            ValueError,
                            WriteRejected,
                        ) as exc:
                            await asyncio.to_thread(
                                self.archive.retry, ticket, attempts
                            )
                            reason = (
                                str(exc)
                                if isinstance(exc, WriteRejected)
                                else type(exc).__name__
                            )
                            logger.warning(
                                "Native Media: 媒体记忆写入失败，保留重试 (%s)", reason
                            )
                            await asyncio.sleep(5)
                        else:
                            await asyncio.to_thread(self.archive.complete, ticket, mid)
                            logger.info(
                                "Native Media: 已保存一条%s记忆",
                                "视频" if content.startswith("video_") else "图片",
                            )
                        continue
                except (sqlite3.Error, OSError) as exc:
                    logger.warning(
                        "Native Media: 记忆队列异常 (%s)", type(exc).__name__
                    )
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=15)
                except TimeoutError:
                    pass
