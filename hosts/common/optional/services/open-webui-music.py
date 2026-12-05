"""
title: Lemonade Music
description: Generate instrumental music with Lemonade's ACE-Step model.
version: 1.1.0
"""

import os
import re
import tempfile
from urllib.parse import urlparse

import aiohttp
from starlette.datastructures import Headers, UploadFile

from open_webui.models.users import Users
from open_webui.routers.files import upload_file_handler
from open_webui.routers.openai import get_openai_runtime_config


def parse_duration(prompt: str) -> tuple[str, int]:
    lines = prompt.splitlines()
    directives = [i for i, line in enumerate(lines) if re.match(r"^\s*duration\s*:", line, re.I)]
    if not directives:
        return prompt.strip(), 30
    if len(directives) != 1:
        raise ValueError("Use only one Duration: line.")

    index = directives[0]
    match = re.fullmatch(
        r"\s*duration\s*:\s*(\d+(?:\.\d+)?)\s*(seconds?|secs?|s|minutes?|mins?|m)?\s*",
        lines[index],
        re.I,
    )
    if not match:
        raise ValueError("Use a line like 'Duration: 120 seconds' or 'Duration: 2 minutes'.")
    amount = float(match.group(1))
    seconds = amount * 60 if (match.group(2) or "").lower().startswith("m") else amount
    if not seconds.is_integer() or not 10 <= seconds <= 600:
        raise ValueError("Music duration must be a whole number of seconds from 10 to 600.")

    del lines[index]
    description = "\n".join(lines).strip()
    if not description:
        raise ValueError("Describe the music as well as specifying its duration.")
    return description, int(seconds)


class Pipe:
    async def pipe(self, body: dict, __user__: dict, __request__):
        messages = body.get("messages", [])
        prompt = next(
            (m.get("content") for m in reversed(messages) if m.get("role") == "user"),
            None,
        )
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Enter a text prompt describing the music to generate.")
        prompt, duration = parse_duration(prompt)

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

        music_api_base = os.environ.get("LEMONADE_MUSIC_API_BASE_URL")
        if not music_api_base:
            raise RuntimeError("The Lemonade music server is not configured.")

        user = await Users.get_user_by_id(__user__["id"])
        if user is None:
            raise RuntimeError("Open WebUI could not identify the requesting user.")

        index = matches[0]
        timeout = aiohttp.ClientTimeout(total=3600, connect=10)
        with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as audio:
            size = 0
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    f"{music_api_base.rstrip('/')}/audio/generations",
                    headers={"Authorization": f"Bearer {keys[index]}"},
                    json={"model": "ACE-Step-Music", "prompt": prompt, "duration": duration},
                ) as response:
                    if response.status != 200:
                        detail = (await response.text())[:500]
                        raise RuntimeError(f"Lemonade music generation failed ({response.status}): {detail}")
                    async for chunk in response.content.iter_chunked(65536):
                        size += len(chunk)
                        if size > 256 * 1024 * 1024:
                            raise RuntimeError("Lemonade returned an audio file larger than 256 MiB.")
                        audio.write(chunk)

            audio.seek(0)
            header = audio.read(12)
            if header[:4] != b"RIFF" or header[8:12] != b"WAVE":
                raise RuntimeError("Lemonade did not return a WAV file.")
            audio.seek(0)
            uploaded = await upload_file_handler(
                __request__,
                file=UploadFile(
                    file=audio,
                    filename="lemonade-music.wav",
                    headers=Headers({"content-type": "audio/wav"}),
                ),
                metadata={},
                process=False,
                process_in_background=False,
                user=user,
            )
        file_id = uploaded["id"] if isinstance(uploaded, dict) else uploaded.id
        return f"[Download generated music](/api/v1/files/{file_id}/content?attachment=true)"
