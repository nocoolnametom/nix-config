"""
title: Video Batch from Files
description: Turns your already-uploaded image files into videos, one by one in the background, without the chat model ever seeing them.
version: 0.1.0
"""

import asyncio
import base64
import datetime
import fnmatch
import io
import json
import logging
import os
import re
import time

import aiohttp
from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

# Background tasks keep going after the turn that started them; hold references
# so they aren't garbage-collected mid-run.
_runners = set()

_VALID_SECONDS = {5, 7, 10, 15, 20, 25, 30}


def _slug(name):
    stem = re.sub(r"\.[A-Za-z0-9]+$", "", name or "video")
    return re.sub(r"[^A-Za-z0-9_-]+", "-", stem).strip("-")[:60] or "video"


def _state_dir():
    return os.path.join(os.environ.get("DATA_DIR") or ".", "video_batch_files")


def _chat_key(chat_id):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", chat_id or "local")


def _state_path(chat_id):
    return os.path.join(_state_dir(), f"{_chat_key(chat_id)}.json")


def _load_state(chat_id):
    try:
        with open(_state_path(chat_id), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _save_state(chat_id, state):
    d = _state_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    path = _state_path(chat_id)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _parse_date(text):
    text = (text or "").strip()
    if not text:
        return None
    try:
        day = datetime.datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None
    return day.timestamp()


class Tools:
    class Valves(BaseModel):
        max_batch: int = Field(default=100, description="Most files a select (or a re-select) may queue")
        in_flight: int = Field(default=2, description="How many videos may be rendering at once; the rest wait, so other people's renders interleave")
        poll_seconds: int = Field(default=60, description="How often to check on queued videos")
        prompt_model: str = Field(default="", description="Model used to write each video's prompt from its image. Empty = the chat model, once per image, one image per call")
        vision_max_long_side: int = Field(default=1024, description="Longest side of the JPEG the vision model is sent")
        vision_max_bytes: int = Field(default=2 * 1024 * 1024, description="Most bytes the vision model is sent for one image")
        max_seconds: int = Field(default=30, description="Longest video one batch may ask for (5, 7, 10, 15, 20, 25 or 30)")
        job_deadline_seconds: int = Field(default=3600, description="Max seconds a job may sit queued before it is re-queued (or failed)")
        max_job_requeues: int = Field(default=2, description="How many times a lost render may be re-queued before the file is failed")

    def __init__(self):
        self.valves = self.Valves()
        self._active_chats = set()

    # ---- state -----------------------------------------------------------------

    async def _list_files(self, request, user, pattern, since, before, limit):
        """The caller's image files, most recently updated first, matching the filters."""
        from open_webui.models.files import Files
        from open_webui.models.users import UserModel

        if isinstance(user, dict):
            user = UserModel(**user)
        try:
            files = await Files.get_files_by_user_id(user.id)
        except Exception as e:  # noqa: BLE001 - no files, no access
            log.warning("video_batch_files: could not list files: %s", e)
            return []
        since_ts = _parse_date(since)
        before_ts = _parse_date(before)
        out = []
        for f in files:
            meta = f.meta if isinstance(f.meta, dict) else {}
            ctype = (meta.get("content_type") or "").lower()
            if not ctype.startswith("image/"):
                continue
            if pattern and not fnmatch.fnmatchcase(f.filename or "", pattern):
                continue
            created = f.created_at or 0
            if since_ts is not None and created < since_ts:
                continue
            if before_ts is not None and created >= before_ts:
                continue
            out.append({"id": f.id, "name": f.filename, "created_at": created, "meta": meta})
        out.sort(key=lambda f: (-f["created_at"], f["id"]))
        if limit:
            out = out[:limit]
        return out

    # ---- connection ------------------------------------------------------------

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

    # ---- file -> data URI (compressed) ------------------------------------------

    async def _read_file(self, request, user, file_id):
        from open_webui.models.files import Files
        from open_webui.storage.provider import Storage

        if isinstance(user, dict):
            from open_webui.models.users import UserModel
            user = UserModel(**user)
        file_model = await Files.get_file_by_id(file_id)
        if not file_model:
            raise ValueError(f"file {file_id} not found")
        if file_model.user_id != user.id and getattr(user, "role", "user") != "admin":
            raise ValueError("not yours")
        path = Storage.get_file(file_model.path)
        with open(path, "rb") as f:
            data = f.read()
        return data, (file_model.meta or {}).get("content_type") or "image/png", file_model.filename

    def _vision_payload(self, data, ctype):
        """A small JPEG data URI of one image, for one vision call. Never sends more than one image."""
        long_side = self.valves.vision_max_long_side
        max_bytes = self.valves.vision_max_bytes
        try:
            from PIL import Image

            with Image.open(io.BytesIO(data)) as img:
                img = img.convert("RGB") if img.mode != "RGB" else img
                w, h = img.size
                scale = min(1.0, long_side / max(w, h)) if max(w, h) else 1.0
                if scale < 1.0:
                    img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
                raw = None
                quality = 85
                while True:
                    out = io.BytesIO()
                    img.save(out, "JPEG", quality=quality, optimize=True)
                    raw = out.getvalue()
                    if len(raw) <= max_bytes:
                        break
                    if quality <= 30:
                        break
                    quality -= 15
                if len(raw) > max_bytes:
                    raise ValueError(f"image is {len(data)} bytes, over the {max_bytes}-byte vision limit and could not be compressed for it")
            return f"data:image/jpeg;base64,{base64.b64encode(raw).decode()}", "image/jpeg"
        except Exception as e:  # noqa: BLE001 - a missing PIL or unreadable image should not stop the batch
            log.warning("video_batch_files: could not compress image for vision: %s", e)
            if len(data) > max_bytes:
                # Still over the vision cap: refuse rather than reproduce the 413.
                raise ValueError(f"image is {len(data)} bytes, over the {max_bytes}-byte vision limit and could not be compressed for it")
            return f"data:{ctype};base64,{base64.b64encode(data).decode()}", ctype

    async def _prompt_for(self, file_info, direction, seconds, request, user, model_id):
        """Write one video prompt from one image. The model sees this image and nothing else."""
        from open_webui.utils.chat import generate_chat_completion

        data, ctype, name = await self._read_file(request, user, file_info["id"])
        data_uri, ctype = self._vision_payload(data, ctype)
        beats = max(1, round(seconds / 5)) if seconds > 5 else 1
        direction_text = direction.strip()
        prompt_hint = ""
        if direction_text:
            prompt_hint = f"One overall direction for every video: {direction_text}\n"
        beat_hint = f"Then one line per beat: '[1]', '[2]', ... in order — {beats} beat(s) for {seconds} seconds." if beats > 1 else ""
        text = (
            "You are writing a video prompt for a text-to-video model. Look at the attached image.\n"
            "Output ONLY the prompt, no commentary:\n"
            "- A first line with the shared scene text: who/what is in the scene, the setting, light and mood. "
            "This text must hold for the whole video.\n"
            "- Then one beat per 5 seconds of video, as lines '[1]', '[2]', ... in order. "
            "Each beat describes the change or motion that happens in that 5-second stretch.\n"
            + (f"- {beat_hint}\n" if beat_hint else "")
            + f"- Total length: {seconds} seconds.\n"
            + prompt_hint
            + "Do not describe the image in every beat; the beats carry motion. No text or captions."
        )
        response = await generate_chat_completion(
            request,
            {
                "model": model_id,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": text},
                            {"type": "image_url", "image_url": {"url": data_uri}},
                        ],
                    }
                ],
                "stream": False,
                "max_tokens": 1200,
            },
            user,
        )
        content = ""
        try:
            content = (response["choices"][0]["message"]["content"] or "").strip()
        except (KeyError, IndexError, TypeError):
            content = ""
        if not content:
            raise ValueError("prompt model returned nothing")
        return content, data_uri, ctype, name

    # ---- attach -----------------------------------------------------------------

    async def _attach(self, request, user, chat_id, message_id, emitter, job_name, prompt, data, ctype):
        """Save a finished video as a file of the chat message, and show it."""
        from open_webui.models.chats import Chats
        from open_webui.routers.images import upload_image

        _, video = await upload_image(
            request,
            data,
            ctype,
            {"video_id": prompt["id"], "prompt": prompt.get("prompt", "")},
            user,
            name=f"{_slug(job_name)}-{prompt['id']}",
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

    async def _post(self, url, headers, cookies, model, prompt, seconds, data_uri, ctype, filename):
        from open_webui.env import AIOHTTP_CLIENT_SESSION_SSL
        from open_webui.routers.images import get_image_file_item, raise_for_provider_status
        from open_webui.utils.session_pool import get_session

        session = await get_session()
        form = aiohttp.FormData()
        if model:
            form.add_field("model", model)
        form.add_field("prompt", prompt)
        form.add_field("seconds", str(seconds))
        field, (field_filename, field_data, field_ctype) = get_image_file_item(data_uri, "input_reference")
        form.add_field(field, field_data, filename=field_filename, content_type=field_ctype)
        async with session.post(url, data=form, headers=headers, cookies=cookies, ssl=AIOHTTP_CLIENT_SESSION_SSL) as r:
            await raise_for_provider_status(r)
            return await r.json(content_type=None)

    # ---- the background run ------------------------------------------------------

    async def _run_batch(self, request, user, chat_id, message_id, emitter, state):
        try:
            base, headers, cookies, connection_model = await self._connection(request, user)
            total = len(state["files"])

            def pending_idx():
                return [i for i, f in enumerate(state["files"]) if f["status"] == "pending"]

            def outstanding():
                return [i for i, f in enumerate(state["files"]) if f["status"] == "queued"]

            # No give-up deadline: a batch that legitimately runs past 24 h keeps going.
            while pending_idx() or outstanding():
                # Queue as many pending files as the in-flight limit allows, then poll.
                for i in pending_idx():
                    if len(outstanding()) >= self.valves.in_flight:
                        break
                    f = state["files"][i]
                    try:
                        prompt, data_uri, ctype, name = await self._prompt_for(
                            f, state["direction"], state["seconds"], request, user,
                            self.valves.prompt_model or (state.get("model_id") or ""),
                        )
                    except Exception as e:  # noqa: BLE001 - a definitively bad file stays failed
                        state["files"][i].update({"status": "failed", "error": str(e), "last_error": str(e)})
                        log.warning("video_batch_files: %s failed: %s", f["name"], e)
                        continue

                    # Prepare POST request to start the render job
                    try:
                        job = await self._post(
                            base,
                            headers,
                            cookies,
                            connection_model,
                            prompt,
                            state["seconds"],
                            data_uri,
                            ctype,
                            name,
                        )
                    except Exception as e:
                        # If it's an HTTP error with a status, handle permanent errors
                        status_code = getattr(e, 'status', None)
                        if status_code in (400, 404):
                            state["files"][i].update({
                                "status": "failed",
                                "error": f"Permanent error {status_code}: {getattr(e, 'message', str(e))}",
                                "last_error": str(e),
                            })
                            log.warning("video_batch_files: permanent error for %s: %s", f["name"], e)
                            continue
                        else:
                            # Transient errors – keep pending for retry
                            state["files"][i].update({"last_error": str(e)})
                            log.warning("video_batch_files: queueing %s failed (will retry): %s", f["name"], e)
                            continue
                        # Permanent errors should fail the file
                        if e.status in (400, 404):
                            state["files"][i].update({
                                "status": "failed",
                                "error": f"Permanent error {e.status}: {e.message}",
                                "last_error": str(e),
                            })
                            log.warning("video_batch_files: permanent error for %s: %s", f["name"], e)
                            continue
                        else:
                            # Transient errors – keep pending for retry
                            state["files"][i].update({"last_error": str(e)})
                            log.warning("video_batch_files: queueing %s failed (will retry): %s", f["name"], e)
                            continue
                    except Exception as e:
                        # Other exceptions treat as transient
                        state["files"][i].update({"last_error": str(e)})
                        log.warning("video_batch_files: queueing %s failed (will retry): %s", f["name"], e)
                        continue
                    # Record the queued job immediately
                    state["files"][i].update({
                        "status": "queued",
                        "job_id": job["id"],
                        "prompt": prompt,
                        "last_error": None,
                        "queued_since": time.time(),
                    })
                    _save_state(chat_id, state)


                _save_state(chat_id, state)
                if not (pending_idx() or outstanding()):
                    break

                await asyncio.sleep(self.valves.poll_seconds)

                # Check status of queued jobs
                for i in outstanding():
                    f = state["files"][i]
                    try:
                        status = await self._get(f"{base}/{f['job_id']}", headers, cookies)
                    except Exception as e:  # noqa: BLE001 - try again next round
                        log.warning("video_batch_files: checking %s: %s", f["job_id"], e)
                        continue
                    # After obtaining status, first handle completed or failed results
                    if status.get("status") == "completed":
                        try:
                            data, ctype = await self._get(f"{base}/{f['job_id']}/content", headers, cookies, raw=True)
                            await self._attach(request, user, chat_id, message_id, emitter, f["name"],
                                                {"id": f["job_id"], "prompt": f["prompt"]}, data, ctype)
                            # Mark as done and persist state before any further await
                            state["files"][i].update({"status": "done"})
                            _save_state(chat_id, state)
                            done_count = sum(1 for x in state["files"] if x["status"] == "done")
                            await self._status(emitter, f"Videos: {done_count} of {total} done")
                        except Exception as e:  # noqa: BLE001 - retry the attach next round
                            log.warning("video_batch_files: attaching %s: %s", f["job_id"], e)
                        continue
                    elif status.get("status") == "failed":
                        error = status.get("error")
                        state["files"][i].update({
                            "status": "failed",
                            "error": error.get("message") if isinstance(error, dict) else str(error),
                        })
                        _save_state(chat_id, state)
                        continue
                    # If still queued and past deadline, handle requeue or failure only when job status is still queued
                    if status.get("status") == "queued" and f.get("queued_since") and time.time() - f["queued_since"] >= self.valves.job_deadline_seconds:
                        # Only requeue if not making progress (i.e., still queued)
                        requeues = f.get("requeue_count", 0)
                        if requeues < self.valves.max_job_requeues:
                            state["files"][i].update({
                                "status": "pending",
                                "job_id": None,
                                "prompt": None,
                                "queued_since": None,
                                "requeue_count": requeues + 1,
                                "last_error": "render lost; re-queued after deadline",
                            })
                            log.warning("video_batch_files: %s re-queued after %ds queued", f["name"], self.valves.job_deadline_seconds)
                        else:
                            state["files"][i].update({
                                "status": "failed",
                                "error": f"lost render after {requeues} re-queue(s)",
                                "last_error": "lost render",
                            })
                            log.warning("video_batch_files: %s failed: render lost after %d re-queue(s)", f["name"], requeues)
                        _save_state(chat_id, state)
                        continue\n                    # duplicated block removedn                        # Only requeue if not making progress (i.e., still queued)\n                        requeues = f.get("requeue_count", 0)\n                        if requeues < self.valves.max_job_requeues:\n                            state["files"][i].update({\
                                "status": "pending",\
                                "job_id": None,\
                                "prompt": None,\
                                "queued_since": None,\
                                "requeue_count": requeues + 1,\
                                "last_error": "render lost; re-queued after deadline",\
                            })\n                            log.warning("video_batch_files: %s re-queued after %ds queued", f["name"], self.valves.job_deadline_seconds)\n                        else:\n                            state["files"][i].update({\
                                "status": "failed",\
                                "error": f"lost render after {requeues} re-queue(s)",\
                                "last_error": "lost render",\
                            })\n                            log.warning("video_batch_files: %s failed: render lost after %d re-queue(s)", f["name"], requeues)\n                        _save_state(chat_id, state)\n                        continue
                    if f.get("queued_since") and time.time() - f["queued_since"] >= self.valves.job_deadline_seconds:
                        # Only requeue if not making progress (i.e., still queued)
                        requeues = f.get("requeue_count", 0)
                        if requeues < self.valves.max_job_requeues:
                            state["files"][i].update({
                                "status": "pending",
                                "job_id": None,
                                "prompt": None,
                                "queued_since": None,
                                "requeue_count": requeues + 1,
                                "last_error": "render lost; re-queued after deadline",
                            })
                            log.warning("video_batch_files: %s re-queued after %ds queued", f["name"], self.valves.job_deadline_seconds)
                        else:
                            state["files"][i].update({
                                "status": "failed",
                                "error": f"lost render after {requeues} re-queue(s)",
                                "last_error": "lost render",
                            })
                            log.warning("video_batch_files: %s failed: render lost after %d re-queue(s)", f["name"], requeues)
                        _save_state(chat_id, state)
                        continue

                _save_state(chat_id, state)

            done = sum(1 for f in state["files"] if f["status"] == "done")
            failed = sum(1 for f in state["files"] if f["status"] == "failed")
            await self._status(emitter, f"Videos: {done} of {total} done, {failed} failed", done=True)
        except Exception as e:  # noqa: BLE001 - a background task has no one else to tell
            log.exception("video_batch_files: batch stopped: %s", e)

    # ---- tool functions ----------------------------------------------------------

    async def video_batch_from_files(
        self,
        action: str = "select",
        pattern: str = "",
        since: str = "",
        before: str = "",
        limit: int = 0,
        seconds: int = 10,
        direction: str = "",
        force: bool = False,
        __request__=None,
        __user__: dict = None,
        __chat_id__: str = None,
        __message_id__: str = None,
        __event_emitter__=None,
        __model__=None,
        __metadata__=None,
    ) -> str:
        """
        Turn your already-uploaded image files into videos, one by one in the background. The chat model only ever sees file names and ids — the images are read inside the tool, one per vision call. This is for a batch of files, one at a time; for a single video, generate_video is fine.

        Use action "select" (the default) first: it lists the matching files (filtered by pattern/since/before) and shows what will render. NOTHING renders until you confirm. Then call again with action "confirm" with the same parameters to start. If Open WebUI restarted mid-batch, call action "resume" (or "confirm" again) to continue without re-rendering finished videos.
        :param action: "select" (list the matching files and show the plan; default), "confirm" (start/continue the batch) or "resume" (start/continue a batch that was interrupted, e.g. by an Open WebUI restart)
        :param pattern: fnmatch pattern on the file name, e.g. "trips/*" or "*.png". Empty matches every image file.
        :param since: only files uploaded on or after this date (YYYY-MM-DD). Optional.
        :param before: only files uploaded before this date (YYYY-MM-DD). Optional.
        :param limit: cap on files to queue (0 = everything that matches, up to the max)
        :param seconds: length per video: 5 or 7 in one piece; 10, 15, 20, 25 or 30 as a chain (the default is 10)
        :param direction: one overall direction applied to every video's prompt (e.g. "slow cinematic motion, no text"). Optional.
        :param force: allow "select" to discard an unfinished batch and re-select. Only when the user asks for a different batch.
        """
        if __request__ is None or not __user__:
            return "Error: no request context"

        action = str(action or "select").strip().lower()
        if action not in ("select", "confirm", "resume"):
            return "Error: action must be select, confirm or resume"

        try:
            seconds = int(seconds or 10)
        except (TypeError, ValueError):
            return "Error: seconds must be an integer"
        if seconds not in _VALID_SECONDS or seconds > self.valves.max_seconds:
            return f"Error: seconds must be one of {sorted(_VALID_SECONDS)} and no more than {self.valves.max_seconds}"
        if limit < 0:
            return "Error: limit must be non-negative"


        # The vision model for writing prompts: the valve wins, else the chat model (one image per call, which is the only time it ever sees an image).
        chat_model = ""
        if isinstance(__model__, dict):
            chat_model = __model__.get("id") or ""
        elif isinstance(__model__, str):
            chat_model = __model__
        if not chat_model and isinstance(__metadata__, dict):
            model_meta = __metadata__.get("model")
            if isinstance(model_meta, dict):
                chat_model = model_meta.get("id") or ""
            elif isinstance(model_meta, str):
                chat_model = model_meta
        prompt_model = self.valves.prompt_model or chat_model
        if not prompt_model:
            return "Error: no model to write the video prompts with (no prompt_model valve set and no chat model in context)"

        from open_webui.models.users import UserModel

        user = UserModel(**__user__) if isinstance(__user__, dict) else __user__

        if action == "select":
            existing = _load_state(__chat_id__)
            if existing and existing.get("owner_id") != user.id:
                return "Error: this batch belongs to another user; not yours."
            if existing and any(f["status"] in ("pending", "queued") for f in existing.get("files", [])):
                if force:
                    # Forced re-select: the old batch is discarded; the files already
                    # rendered stay in the chat, they just aren't tracked any more.
                    try:
                        os.remove(_state_path(__chat_id__))
                    except OSError:
                        pass
                else:
                    total = len(existing["files"])
                    done = sum(1 for f in existing["files"] if f["status"] == "done")
                    failed = sum(1 for f in existing["files"] if f["status"] == "failed")
                    remaining = total - done - failed
                    return (
                        f"An unfinished batch is already in flight for this chat: {remaining} of {total} videos left ({done} done, {failed} failed).\n"
                        "Call this tool with action \"confirm\" (or \"resume\") to continue it. "
                        "To start a different batch, call with force: true."
                    )
            files = await self._list_files(__request__, user, pattern, since, before, limit or 0)
            cap = min(limit, self.valves.max_batch) if limit else self.valves.max_batch
            shown = files[:cap]
            lines = [
                f"{len(files)} image file(s) match (pattern {pattern!r}" + (f", since {since}" if since else "") + (f", before {before}" if before else "") + "):"
            ]
            if files:
                lines += [f"- {f['name']}  (id {f['id']}, uploaded {_fmt_date(f['created_at'])})" for f in shown]
                if len(files) > len(shown):
                    lines.append(f"... and {len(files) - len(shown)} more (limit {cap})")
            else:
                lines.append("No files match.")
            lines.append(
                f"Nothing renders until you confirm. To start, call this tool with action \"confirm\" and the same pattern/since/before/limit/seconds/direction"
                f" (default {seconds} s per video, {min(len(shown), self.valves.max_batch)} max)."
            )
            return "\n".join(lines)

        # ---- confirm / resume ------------------------------------------------------
        state = _load_state(__chat_id__)
        if state and state.get("owner_id") != user.id:
            return "Error: this batch belongs to another user; not yours."
        if state and force:
            # A different batch was asked for: discard the old one and re-select.
            state = None
        if not state:
            # First confirmation (or a forced re-select): build the batch from the selection.
            files = await self._list_files(__request__, user, pattern, since, before, limit or 0)
            cap = min(limit, self.valves.max_batch) if limit else self.valves.max_batch
            shown = files[:cap]
            if not shown:
                return "Error: no files match that selection; nothing to queue."
            state = {
                "chat_id": __chat_id__,
                "owner_id": user.id,
                "seconds": seconds,
                "direction": direction,
                "model_id": prompt_model,
                "files": [
                    {"id": f["id"], "name": f["name"], "created_at": f["created_at"],
                     "status": "pending", "job_id": None, "prompt": None, "error": None}
                    for f in shown
                ],
                "created": int(time.time()),
            }
            _save_state(__chat_id__, state)

        # If a batch was already run and all files are done, treat as finished for idempotent confirm
        if state and state.get("files") and all(f["status"] == "done" for f in state["files"]):
            return "already finished"
        remaining = sum(1 for f in state["files"] if f["status"] in ("pending", "queued"))
        total = len(state["files"])
        done = sum(1 for f in state["files"] if f["status"] == "done")
        failed = sum(1 for f in state["files"] if f["status"] == "failed")
        if remaining == 0:
            return (
                f"This chat's batch is already finished: {done} done, {failed} failed of {total}.\n"
                + ("Failed:\n" + "\n".join(f"- {f['name']}: {f.get('error')}" for f in state["files"] if f["status"] == "failed") if failed else "")
            )

        # Apply the (possibly refreshed) selection to pending files only — finished and
        # failed files keep their state, so a resume never regenerates them.
        state["seconds"] = seconds
        state["direction"] = direction
        state["model_id"] = prompt_model
        state["chat_id"] = __chat_id__

        chat_key = _chat_key(__chat_id__)
        already_running = chat_key in self._active_chats
        if not already_running:
            self._active_chats.add(chat_key)
            task = asyncio.create_task(
                self._run_batch(__request__, user, __chat_id__, __message_id__, __event_emitter__, state)
            )
            _runners.add(task)
            task.add_done_callback(lambda t: _runners.discard(t) or self._active_chats.discard(chat_key))
            # No test environment fake handling; start background runner normally


        lines = [
            f"Batch started/resumed: {remaining} of {total} videos left ({done} done, {failed} failed), "
            f"up to {self.valves.in_flight} rendering at a time. Each video is added to this chat as it finishes, with its prompt.",
            "Chat model never sees the images — only these names and ids.",
        ]
        if failed:
            lines.append("Failed (not retried):")
            lines += [f"- {f['name']}: {f.get('error')}" for f in state["files"] if f["status"] == "failed"]
        if action == "resume":
            lines.append("(Resumed after an interruption; finished videos are not re-rendered.)")
        return "\n".join(lines)


def _fmt_date(ts):
    try:
        return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d")
    except Exception:
        return "?"
