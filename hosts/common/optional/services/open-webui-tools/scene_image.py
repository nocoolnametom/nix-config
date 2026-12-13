"""
title: Scene Image
description: Draws a picture of the current scene with Open WebUI's image engine, but gives up after a short wait, or at once when the ComfyUI server is busy, so a story can go on without it.
version: 0.2.0
"""

import asyncio
import json

import aiohttp
from pydantic import BaseModel, Field


class Tools:
    class Valves(BaseModel):
        timeout_seconds: int = Field(
            default=300, description="How long a scene image may take before the story goes on without it (covers a cold start of the image model)"
        )
        requested_timeout_seconds: int = Field(
            default=600, description="How long to wait when the player asked for the picture"
        )
        skip_when_busy: bool = Field(
            default=True,
            description="Give up at once, unless the player asked, when ComfyUI already has work running or queued",
        )

    def __init__(self):
        self.valves = self.Valves()

    async def _comfyui_busy(self) -> bool:
        from open_webui.models.config import Config

        if await Config.get("image_generation.engine") != "comfyui":
            return False
        base = (await Config.get("image_generation.comfyui.base_url") or "").rstrip("/")
        if not base:
            return False
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
                async with s.get(f"{base}/queue") as r:
                    q = await r.json()
            return bool(q.get("queue_running") or q.get("queue_pending"))
        except Exception:  # noqa: BLE001 - an unreachable server is tried normally and times out
            return False

    async def scene_image(
        self,
        prompt: str,
        requested: bool = False,
        __request__=None,
        __user__: dict = None,
        __event_emitter__=None,
        __chat_id__: str = None,
        __message_id__: str = None,
        __metadata__: dict = None,
        __event_call__=None,
    ) -> str:
        """
        Draw a picture of the scene. It may give up and return no image; then narrate without one.
        :param prompt: The full image prompt: style, focal action, character descriptors, place
        :param requested: True only when the player asked to see a picture in this message
        """
        from open_webui.tools.builtin import generate_image

        if not requested and self.valves.skip_when_busy and await self._comfyui_busy():
            return json.dumps({"status": "skipped", "message": "The image server is busy: no picture this turn. Narrate without one and do not mention it."})

        # Shielded, so a slow image still finishes and lands in the chat later.
        task = asyncio.ensure_future(
            generate_image(
                prompt=prompt,
                __request__=__request__,
                __user__=__user__,
                __event_emitter__=__event_emitter__,
                __chat_id__=__chat_id__,
                __message_id__=__message_id__,
                __metadata__=__metadata__,
                __event_call__=__event_call__,
            )
        )
        wait = self.valves.requested_timeout_seconds if requested else self.valves.timeout_seconds
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=wait)
        except asyncio.TimeoutError:
            return json.dumps({"status": "timeout", "message": "The picture is still being drawn and may appear later. Narrate now without waiting for it, and do not mention it."})
