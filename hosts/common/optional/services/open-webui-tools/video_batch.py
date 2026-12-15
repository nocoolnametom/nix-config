"""
title: Video Batch
description: Makes videos from many images at once without holding the chat open, adding each video to the chat as it finishes.
version: 0.1.0
"""

import asyncio
import logging
import re
import time

import aiohttp
from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

# Followers keep running after the turn that started them; hold references so
# they aren't garbage-collected mid-run.
_followers = set()


def _slug(name):
    stem = re.sub(r"\.[A-Za-z0-9]+$", "", name or "video")
    return re.sub(r"[^A-Za-z0-9_-]+", "-", stem).strip("-")[:60] or "video"


class Tools:
    class Valves(BaseModel):
        max_videos: int = Field(default=40, description="Most videos one queue_videos call may start")
        poll_seconds: int = Field(default=60, description="How often to check on queued videos")
        give_up_hours: int = Field(default=24, description="Stop following a batch after this long")

    def __init__(self):
        self.valves = self.Valves()

    async def _connection(self, request, user):
        """The video connection's base URL, headers, cookies and model, as Open WebUI's own video generation uses them."""
        from open_webui.utils.headers import get_headers_and_cookies
        from open_webui.utils.videos.connections import resolve_video_model

        connection, model = await resolve_video_model(request, user, None)
        headers, cookies = await get_headers_and_cookies(
            request, connection["url"], connection["key"], connection.get("config") or {}, {}, user=user
        )
        headers.pop("Content-Type", None)
        return f"{connection['url']}/videos", headers, cookies, model

    async def _get(self, url, headers, cookies, raw=False):
        from open_webui.env import AIOHTTP_CLIENT_SESSION_SSL
        from open_webui.routers.images import raise_for_provider_status
        from open_webui.utils.session_pool import get_session

        session = await get_session()
        async with session.get(url, headers=headers, cookies=cookies, ssl=AIOHTTP_CLIENT_SESSION_SSL) as r:
            await raise_for_provider_status(r)
            if raw:
                return await r.read(), (r.headers.get("content-type") or "video/mp4").split(";")[0]
            return await r.json(content_type=None)

    async def _attached_names(self, chat_id):
        from open_webui.models.chats import Chats

        chat = await Chats.get_chat_by_id(chat_id) if chat_id else None
        messages = ((chat.chat if chat else {}) or {}).get("history", {}).get("messages", {})
        return {f.get("name") or "" for m in messages.values() for f in (m.get("files") or [])}

    async def _attach(self, request, user, chat_id, message_id, emitter, job, data, ctype):
        """Save a finished video as a file of the chat message, and show it."""
        from open_webui.models.chats import Chats
        from open_webui.routers.images import upload_image

        _, video = await upload_image(
            request,
            data,
            ctype,
            {"video_id": job["id"], "prompt": job.get("prompt", "")},
            user,
            name=f"{_slug(job['name'])}-{job['id']}",
        )
        files = [{"type": "video", **video}]
        if chat_id and message_id and not chat_id.startswith("local:"):
            saved = await Chats.add_message_files_by_id_and_message_id(chat_id, message_id, files)
            files = saved if saved is not None else files
        if emitter:
            await emitter({"type": "chat:message:files", "data": {"files": files}})

    async def _status(self, emitter, text, done=False):
        if emitter:
            await emitter({"type": "status", "data": {"description": text, "done": done}})

    async def _follow(self, request, user, chat_id, message_id, emitter, jobs):
        """Check on the jobs until each is done, adding every finished video to the chat."""
        try:
            base, headers, cookies, _ = await self._connection(request, user)
            pending = {j["id"]: j for j in jobs}
            failed = []
            deadline = time.monotonic() + 3600 * self.valves.give_up_hours
            while pending and time.monotonic() < deadline:
                await asyncio.sleep(self.valves.poll_seconds)
                for job_id, job in list(pending.items()):
                    try:
                        status = await self._get(f"{base}/{job_id}", headers, cookies)
                        if status.get("status") == "completed":
                            data, ctype = await self._get(f"{base}/{job_id}/content", headers, cookies, raw=True)
                            await self._attach(request, user, chat_id, message_id, emitter, job, data, ctype)
                            del pending[job_id]
                        elif status.get("status") == "failed":
                            error = status.get("error")
                            failed.append(f"{job['name']}: {error.get('message') if isinstance(error, dict) else error}")
                            del pending[job_id]
                    except Exception as e:  # noqa: BLE001 - try again next round
                        log.warning("video_batch: checking %s: %s", job_id, e)
                finished = len(jobs) - len(pending) - len(failed)
                await self._status(emitter, f"Videos: {finished} of {len(jobs)} done" + (f", {len(failed)} failed" if failed else ""), not pending)
            if failed:
                log.warning("video_batch: failed: %s", "; ".join(failed))
        except Exception as e:  # noqa: BLE001 - a background task has no one else to tell
            log.exception("video_batch: follower stopped: %s", e)

    async def queue_videos(
        self,
        videos: list[dict],
        __request__=None,
        __user__: dict = None,
        __chat_id__: str = None,
        __message_id__: str = None,
        __event_emitter__=None,
    ) -> str:
        """
        Start making a video from each of several images at once, without waiting for them: each video is
        added to this chat by itself as it finishes (videos take minutes each, so a batch can take hours).
        Use it when the user gives several images to turn into videos; for a single video, generate_video
        is fine. Afterwards, tell the user what you queued; when they ask how it is going, call collect_videos.
        :param videos: One entry per video, as objects with: "image" (the image's url or id, as listed in <attached_files>), "name" (the image's file name, to report back), "seconds" (its length: 5 or 7 in one piece; 10, 15, 20, 25 or 30 as a chain of 5-second parts), and "prompt" (the video prompt; for a chain, the text before "[1]" is said in every part and lines "[1]", "[2]", ... are the beats in order; anything that must hold for the whole video, such as who is where and their pose, goes in that shared text, never in a beat, since each part is rendered from the shared text plus its own beat)
        """
        from open_webui.env import AIOHTTP_CLIENT_SESSION_SSL
        from open_webui.models.users import UserModel
        from open_webui.routers.images import get_image_file_item, load_url_image, raise_for_provider_status
        from open_webui.utils.session_pool import get_session

        if __request__ is None or not __user__:
            return "Error: no request context"
        if not videos:
            return "Error: no videos given"
        if len(videos) > self.valves.max_videos:
            return f"Error: at most {self.valves.max_videos} videos at a time; split the batch"
        user = UserModel(**__user__)
        base, headers, cookies, model = await self._connection(__request__, user)
        session = await get_session()

        queued, problems = [], []
        for number, video in enumerate(videos, 1):
            name = str(video.get("name") or f"video {number}")
            try:
                prompt = str(video["prompt"]).strip()
                form = aiohttp.FormData()
                if model:
                    form.add_field("model", model)
                form.add_field("prompt", prompt)
                form.add_field("seconds", str(int(video.get("seconds") or 5)))
                image = await load_url_image(str(video["image"]), user)
                field, (filename, data, ctype) = get_image_file_item(image, "input_reference")
                form.add_field(field, data, filename=filename, content_type=ctype)
                async with session.post(base, data=form, headers=headers, cookies=cookies, ssl=AIOHTTP_CLIENT_SESSION_SSL) as r:
                    await raise_for_provider_status(r)
                    job = await r.json(content_type=None)
                queued.append({"id": job["id"], "name": name, "seconds": job.get("seconds"), "prompt": prompt})
            except Exception as e:  # noqa: BLE001 - report it and go on with the rest
                problems.append(f"{name}: {getattr(e, 'detail', None) or e}")

        if queued:
            task = asyncio.create_task(
                self._follow(__request__, user, __chat_id__, __message_id__, __event_emitter__, queued)
            )
            _followers.add(task)
            task.add_done_callback(_followers.discard)
            await self._status(__event_emitter__, f"Videos: 0 of {len(queued)} done")

        lines = [f"Queued {len(queued)} of {len(videos)} videos; each is added to this chat when it finishes."]
        lines += [f"- {q['name']}: {q['seconds']} s, job {q['id']}" for q in queued]
        if problems:
            lines.append("Not queued:")
            lines += [f"- {p}" for p in problems]
        lines.append("Job ids for collect_videos: " + ", ".join(q["id"] for q in queued))
        return "\n".join(lines)

    async def collect_videos(
        self,
        job_ids: list[str],
        __request__=None,
        __user__: dict = None,
        __chat_id__: str = None,
        __message_id__: str = None,
        __event_emitter__=None,
    ) -> str:
        """
        Report how the videos queue_videos started are doing, and add any finished one that isn't in this
        chat yet (for instance after Open WebUI restarted while they rendered).
        :param job_ids: The job ids queue_videos returned
        """
        from open_webui.models.users import UserModel

        if __request__ is None or not __user__:
            return "Error: no request context"
        user = UserModel(**__user__)
        base, headers, cookies, _ = await self._connection(__request__, user)
        have = await self._attached_names(__chat_id__)
        counts, lines = {}, []
        for job_id in job_ids:
            try:
                status = await self._get(f"{base}/{job_id}", headers, cookies)
            except Exception as e:  # noqa: BLE001 - report it per job
                lines.append(f"- {job_id}: unknown ({getattr(e, 'detail', None) or e})")
                continue
            state = status.get("status", "unknown")
            counts[state] = counts.get(state, 0) + 1
            if state == "completed":
                if any(job_id in n for n in have):
                    lines.append(f"- {job_id}: done, in the chat")
                else:
                    data, ctype = await self._get(f"{base}/{job_id}/content", headers, cookies, raw=True)
                    await self._attach(__request__, user, __chat_id__, __message_id__, __event_emitter__,
                                       {"id": job_id, "name": "video"}, data, ctype)
                    lines.append(f"- {job_id}: done, added now")
            elif state == "failed":
                error = status.get("error")
                lines.append(f"- {job_id}: failed: {error.get('message') if isinstance(error, dict) else error}")
            else:
                lines.append(f"- {job_id}: {state}, {status.get('progress', 0)}%")
        summary = ", ".join(f"{n} {s}" for s, n in sorted(counts.items()))
        return f"{len(job_ids)} videos: {summary}\n" + "\n".join(lines)
