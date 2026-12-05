"""
title: Lemonade Sound Effects
description: Generate sound effects with Lemonade's ThinkSound model.
version: 1.0.0
"""

import io
import os
from urllib.parse import urlparse

import aiohttp
from starlette.datastructures import Headers, UploadFile

from open_webui.models.users import Users
from open_webui.routers.files import upload_file_handler
from open_webui.routers.openai import get_openai_runtime_config


class Pipe:
    async def pipe(self, body: dict, __user__: dict, __request__):
        messages = body.get("messages", [])
        prompt = next(
            (m.get("content") for m in reversed(messages) if m.get("role") == "user"),
            None,
        )
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Enter a text prompt describing the sound effect to generate.")

        enabled, urls, keys, configs = await get_openai_runtime_config()
        matches = [
            i
            for i, url in enumerate(urls)
            if urlparse(url).hostname in ("127.0.0.1", "localhost", "::1")
            and urlparse(url).path.rstrip("/") == "/api/v1"
            and configs.get(str(i), {}).get("enable", True)
        ]
        if not enabled or len(matches) != 1 or matches[0] >= len(keys) or not keys[matches[0]]:
            raise RuntimeError("The enabled local Lemonade connection is not configured.")

        audio_api_base = os.environ.get("LEMONADE_MUSIC_API_BASE_URL")
        if not audio_api_base:
            raise RuntimeError("The Lemonade audio server is not configured.")

        user = await Users.get_user_by_id(__user__["id"])
        if user is None:
            raise RuntimeError("Open WebUI could not identify the requesting user.")

        index = matches[0]
        timeout = aiohttp.ClientTimeout(total=900, connect=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                f"{audio_api_base.rstrip('/')}/audio/generations",
                headers={"Authorization": f"Bearer {keys[index]}"},
                json={"model": "ThinkSound-SFX", "prompt": prompt.strip(), "duration": 10},
            ) as response:
                if response.status != 200:
                    detail = (await response.text())[:500]
                    raise RuntimeError(f"Lemonade sound generation failed ({response.status}): {detail}")
                audio = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    audio.extend(chunk)
                    if len(audio) > 32 * 1024 * 1024:
                        raise RuntimeError("Lemonade returned an audio file larger than 32 MiB.")

        if audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
            raise RuntimeError("Lemonade did not return a WAV file.")

        uploaded = await upload_file_handler(
            __request__,
            file=UploadFile(
                file=io.BytesIO(audio),
                filename="lemonade-sound-effect.wav",
                headers=Headers({"content-type": "audio/wav"}),
            ),
            metadata={},
            process=False,
            process_in_background=False,
            user=user,
        )
        file_id = uploaded["id"] if isinstance(uploaded, dict) else uploaded.id
        return f"[Download generated sound effect](/api/v1/files/{file_id}/content?attachment=true)"
