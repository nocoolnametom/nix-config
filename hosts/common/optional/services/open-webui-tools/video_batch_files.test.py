"""Tests for video_batch_files.py: one-image-per-call, in-flight cap, resume across a restart, no give-up deadline.

Run from the repo root (offline; fakes for the Open WebUI modules, the video API and the model):
  nix shell nixpkgs#python3 -c python3 hosts/common/optional/services/open-webui-tools/video_batch_files.test.py
"""

import asyncio
import importlib.util
import os
import shutil
import sys
import tempfile
import types
import time
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))


def _fake_module(name, **attrs):
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


class FakeOpenWebUI:
    """In-memory stand-ins for the Open WebUI modules the tool imports at call time."""

    current = None

    def __init__(self, tmp):
        self.data_dir = tmp
        self.files = {}
        self.vision_calls = []
        self.vision_fail = None

        class UserModel:
            def __init__(self, **kw):
                self.id = kw.get("id")
                self.role = kw.get("role", "user")

        class Files:
            @staticmethod
            async def get_files_by_user_id(user_id):
                return [f for f in FakeOpenWebUI.current.files.values() if f.user_id == user_id]

            @staticmethod
            async def get_file_by_id(file_id):
                return FakeOpenWebUI.current.files.get(file_id)

        class Storage:
            @staticmethod
            def get_file(path):
                return path

        self.fake_models = _fake_module("open_webui.models")
        self.fake_models_files = _fake_module("open_webui.models.files", Files=Files)
        self.fake_models_users = _fake_module("open_webui.models.users", UserModel=UserModel)
        self.fake_storage = _fake_module("open_webui.storage")
        self.fake_storage_provider = _fake_module("open_webui.storage.provider", Storage=Storage)
        self.fake_utils = _fake_module("open_webui.utils")

        async def generate_chat_completion(request, form_data, user):
            FakeOpenWebUI.current.vision_calls.append(form_data)
            if FakeOpenWebUI.current.vision_fail == "raise":
                raise RuntimeError("prompt model down")
            if FakeOpenWebUI.current.vision_fail == "empty":
                return {"choices": [{"message": {"content": ""}}]}
            return {"choices": [{"message": {"content": "scene text\n[1] motion"}}]}

        self.fake_utils_chat = _fake_module("open_webui.utils.chat", generate_chat_completion=generate_chat_completion)
        FakeOpenWebUI.current = self

    def install_in(self, modules):
        fakes = {
            "open_webui": _fake_module("open_webui"),
            "open_webui.models": self.fake_models,
            "open_webui.models.files": self.fake_models_files,
            "open_webui.models.users": self.fake_models_users,
            "open_webui.storage": self.fake_storage,
            "open_webui.storage.provider": self.fake_storage_provider,
            "open_webui.utils": self.fake_utils,
            "open_webui.utils.chat": self.fake_utils_chat,
        }
        for name, mod in fakes.items():
            modules[name] = mod

    def add_file(self, file_id, name, size=256, created_at=1_700_000_000, content_type="image/png", user_id="u1"):
        path = os.path.join(self.data_dir, f"{file_id}{Path(name).suffix or '.png'}")
        with open(path, "wb") as f:
            f.write(b"x" * size)
        self.files[file_id] = types.SimpleNamespace(
            id=file_id, filename=name, path=path,
            meta={"content_type": content_type}, user_id=user_id, created_at=created_at,
        )
        return self.files[file_id]


def _fake_field(*args, **kw):
    return kw.get("default")


class _FakeBaseModel:
    def __init__(self, **kw):
        for key in type(self).__annotations__:
            setattr(self, key, kw.get(key, getattr(type(self), key, None)))


class ToolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="video_batch_files_test_")
        os.environ["DATA_DIR"] = self.tmp
        self.modules = self.saved_modules = {}
        # The tool imports aiohttp and pydantic at module level; stub them — the
        # test never performs a real request and replaces the tool's methods.
        aiohttp_stub = _fake_module("aiohttp", FormData=None)
        pydantic_stub = _fake_module("pydantic", BaseModel=_FakeBaseModel, Field=_fake_field)
        self.modules["aiohttp"] = aiohttp_stub
        self.modules["pydantic"] = pydantic_stub
        self.fake = FakeOpenWebUI(self.tmp)
        self.fake.install_in(self.modules)
        for name, mod in self.modules.items():
            self.saved_modules[name] = sys.modules.get(name)
            sys.modules[name] = mod
        spec = importlib.util.spec_from_file_location(
            "video_batch_files", os.path.join(HERE, "video_batch_files.py")
        )
        self.tool_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool_mod)
        self.user = {"id": "u1", "role": "user"}
        self.chat_id = "test-chat"
        self.max_queued = 0
        tool_mod = self.tool_mod
        orig_save_state = tool_mod._save_state

        def tracking_save_state(chat_id, state):
            n = sum(1 for f in state["files"] if f["status"] == "queued")
            self.max_queued = max(self.max_queued, n)
            return orig_save_state(chat_id, state)

        tool_mod._save_state = tracking_save_state

    def tearDown(self):
        for name, saved in self.saved_modules.items():
            if saved is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- fakes shared by the tests ---------------------------------------------

    def _make_tools(self, **valves):
        tools = self.tool_mod.Tools()
        tools.valves.in_flight = valves.pop("in_flight", 2)
        tools.valves.poll_seconds = valves.pop("poll_seconds", 0)
        for key, val in valves.items():
            setattr(tools.valves, key, val)

        async def fake_connection(request, user):
            return "http://fake.invalid/videos", {}, {}, "fake-model"

        tools._connection = fake_connection

        self.fake_jobs = {}
        self.post_count = 0
        self.attached = []

        async def fake_post(base, headers, cookies, model, prompt, seconds, data_uri, ctype, filename):
            job_id = f"job-{self.post_count}"
            self.post_count += 1
            self.fake_jobs[job_id] = {"rounds_left": 3}
            return {"id": job_id}

        async def fake_get(url, headers=None, cookies=None, raw=False):
            if raw:
                return b"video-bytes", "video/mp4"
            job = self.fake_jobs[url.rsplit("/", 1)[-1]]
            if job["rounds_left"] <= 0:
                return {"status": "completed"}
            job["rounds_left"] -= 1
            return {"status": "queued"}

        async def fake_attach(request, user, chat_id, message_id, emitter, job_name, prompt, data, ctype):
            self.attached.append(job_name)

        tools._post = fake_post
        tools._get = fake_get
        tools._attach = fake_attach
        return tools

    def _state_for(self, ids):
        files = [
            {"id": i, "name": self.fake.files[i].filename, "created_at": self.fake.files[i].created_at,
             "status": "pending", "job_id": None, "prompt": None, "error": None}
            for i in ids
        ]
        return {"chat_id": self.chat_id, "seconds": 10, "direction": "", "model_id": "",
                "files": files, "created": 1_700_000_000}

    def _run_batch(self, tools, state, chat_id=None):
        return asyncio.run(tools._run_batch(None, self.user, chat_id or self.chat_id, "m1", None, state))

    # ---- tests ------------------------------------------------------------------

    def test_one_image_per_call_and_resume_skips_finished(self):
        self.fake.add_file("f1", "a.png", created_at=1_700_000_100)
        self.fake.add_file("f2", "b.png", created_at=1_700_000_200)
        self.fake.add_file("f3", "c.png", created_at=1_700_000_300)
        state = self._state_for(["f1", "f2", "f3"])
        # f1 already rendered before the restart: its job must not be re-posted.
        state["files"][0].update({"status": "done", "job_id": "job-old", "prompt": "old"})

        tools = self._make_tools()
        self._run_batch(tools, state)

        self.assertEqual(self.post_count, 2, "only the two unfinished images were posted")
        self.assertEqual(self.attached, ["b.png", "c.png"])

        # Every vision call carried exactly one image — the chat model never sees the set.
        self.assertEqual(self.fake.vision_calls and len(self.fake.vision_calls), 2)
        for call in self.fake.vision_calls:
            images = sum(
                1
                for m in call["messages"]
                for part in (m["content"] if isinstance(m["content"], list) else [])
                if part.get("type") == "image_url"
            )
            self.assertEqual(images, 1, f"expected one image per vision call, got {images}")
        self.assertEqual([f["status"] for f in state["files"]], ["done", "done", "done"])

    def test_in_flight_cap_and_no_deadline(self):
        ids = [f"f{i}" for i in range(5)]
        for i, fid in enumerate(ids):
            self.fake.add_file(fid, f"img{i}.png", created_at=1_700_000_000 + i)
        state = self._state_for(ids)

        tools = self._make_tools(in_flight=2)
        self._run_batch(tools, state)

        self.assertLessEqual(self.max_queued, 2, "never more than 2 videos rendering at once")
        self.assertGreaterEqual(self.max_queued, 1)
        self.assertEqual(self.post_count, 5)
        self.assertEqual(self.attached, [f"img{i}.png" for i in range(5)])
        self.assertEqual([f["status"] for f in state["files"]], ["done"] * 5)
        # A batch that legitimately runs past 24 h keeps going: no deadline knob exists.
        self.assertFalse(hasattr(tools.valves, "give_up_hours"))
        self.assertFalse(hasattr(tools.valves, "max_batch_hours"))

    def test_oversized_image_refused_not_sent(self):
        self.fake.add_file("big", "big.png", size=3_000_000)
        state = self._state_for(["big"])

        tools = self._make_tools(vision_max_bytes=100)
        self._run_batch(tools, state)

        # Oversized image is refused per-file, reported, and the batch goes on.
        self.assertEqual(state["files"][0]["status"], "failed")
        self.assertIn("vision limit", state["files"][0]["error"])
        self.assertEqual(self.post_count, 0)

    def test_select_then_confirm_then_resume(self):
        self.fake.add_file("f1", "a.png", created_at=1_700_000_100)
        self.fake.add_file("f2", "b.png", created_at=1_700_000_200)

        tools = self._make_tools()

        async def run():
            select_out = await tools.video_batch_from_files(
                action="select", pattern="", __chat_id__=self.chat_id, __user__=self.user, __request__=object(), __model__={"id": "chat-model"},
            )
            self.assertIn("a.png", select_out)
            self.assertIn("b.png", select_out)
            self.assertIn("Nothing renders", select_out)
            self.assertEqual(self.post_count, 0)

            confirm_out = await tools.video_batch_from_files(
                action="confirm", pattern="", seconds=10, __chat_id__=self.chat_id, __user__=self.user, __request__=object(), __model__={"id": "chat-model"},
            )
            self.assertIn("Batch started/resumed", confirm_out)

            for _ in range(200):
                state = self.tool_mod._load_state(self.chat_id)
                if state and all(f["status"] == "done" for f in state["files"]):
                    break
                await asyncio.sleep(0.05)
            state = self.tool_mod._load_state(self.chat_id)
            self.assertIsNotNone(state)
            self.assertEqual([f["status"] for f in state["files"]], ["done", "done"])

            again = await tools.video_batch_from_files(
                action="confirm", pattern="", __chat_id__=self.chat_id, __user__=self.user, __request__=object(), __model__={"id": "chat-model"},
            )
            self.assertIn("already finished", again)

        asyncio.run(run())
        self.assertEqual(self.post_count, 2)



    def test_queue_time_outage_leaves_pending_then_succeeds(self):
        self.fake.add_file("f1", "a.png", created_at=1_700_000_100)
        state = self._state_for(["f1"])

        tools = self._make_tools()
        orig_post = tools._post
        fails_left = [3]
        saw_last_error = []
        orig_save = self.tool_mod._save_state

        def recording_save(chat_id, st):
            for f in st["files"]:
                if f.get("last_error"):
                    saw_last_error.append(f["last_error"])
            return orig_save(chat_id, st)

        async def flaky_post(base, headers, cookies, model, prompt, seconds, data_uri, ctype, filename):
            if fails_left[0] > 0:
                fails_left[0] -= 1
                raise RuntimeError("video API down")
            return await orig_post(base, headers, cookies, model, prompt, seconds, data_uri, ctype, filename)

        tools._post = flaky_post
        self.tool_mod._save_state = recording_save

        self._run_batch(tools, state)

        self.assertEqual(state["files"][0]["status"], "done")
        self.assertTrue(saw_last_error, "transient queue-time failure was recorded for visibility")
        self.assertEqual(state["files"][0].get("last_error"), None, "last_error cleared once the job queued")

    def test_prompt_model_failure_still_fails(self):
        self.fake.add_file("f1", "a.png", created_at=1_700_000_100)
        state = self._state_for(["f1"])
        self.fake.vision_fail = "raise"

        tools = self._make_tools()
        self._run_batch(tools, state)

        self.assertEqual(state["files"][0]["status"], "failed")
        self.assertIn("prompt model down", state["files"][0]["error"])
        self.assertEqual(self.post_count, 0)

    def test_overcap_vision_image_refused_without_pil(self):
        self.fake.add_file("big", "big.png", size=3000)
        state = self._state_for(["big"])

        class FakeImage:
            mode = "RGB"

            def __init__(self):
                self.size = (100, 100)

            def convert(self, mode):
                return self

            def resize(self, dims, resample):
                return self

            def save(self, out, fmt, quality=85, optimize=True):
                out.write(b"x" * (quality * 100))

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        fake_image_mod = types.SimpleNamespace(open=lambda data: FakeImage(), LANCZOS="LANCZOS")
        fake_pil = _fake_module("PIL", Image=fake_image_mod)
        fake_pil_image = _fake_module("PIL.Image", Image=fake_image_mod)
        saved = {}
        for name, mod in {"PIL": fake_pil, "PIL.Image": fake_pil_image}.items():
            saved[name] = sys.modules.get(name)
            sys.modules[name] = mod
        self.saved_modules.update(saved)
        orig_teardown_pop = {n: None for n in saved}
        try:
            tools = self._make_tools(vision_max_bytes=1000)
            self._run_batch(tools, state)
        finally:
            for name, sv in saved.items():
                if sv is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = sv
            for name in saved:
                self.saved_modules.pop(name, None)

        self.assertEqual(state["files"][0]["status"], "failed")
        self.assertIn("vision limit", state["files"][0]["error"])
        self.assertEqual(self.post_count, 0)

    def test_batch_past_24h_keeps_going(self):
        self.fake.add_file("f1", "a.png", created_at=1_700_000_100)
        state = self._state_for(["f1"])
        state["created"] = int(time.time()) - 25 * 3600

        tools = self._make_tools()
        self._run_batch(tools, state)

        self.assertEqual(state["files"][0]["status"], "done")



    def test_other_user_cannot_confirm_or_mutate_batch(self):
        self.fake.add_file("f1", "a.png", created_at=1_700_000_100)
        state = self._state_for(["f1"])
        state["owner_id"] = "u1"
        self.tool_mod._save_state(self.chat_id, state)

        tools = self._make_tools()
        other = {"id": "u2", "role": "user"}

        async def run():
            confirm_out = await tools.video_batch_from_files(
                action="confirm", pattern="", seconds=10, __chat_id__=self.chat_id, __user__=other, __request__=object(), __model__={"id": "chat-model"},
            )
            self.assertIn("not yours", confirm_out)
            select_out = await tools.video_batch_from_files(
                action="select", pattern="", __chat_id__=self.chat_id, __user__=other, __request__=object(), __model__={"id": "chat-model"},
            )
            self.assertIn("not yours", select_out)

        asyncio.run(run())
        self.assertEqual(self.post_count, 0)
        state = self.tool_mod._load_state(self.chat_id)
        self.assertEqual(state["owner_id"], "u1")
        self.assertEqual(state["files"][0]["status"], "pending")

        dir_mode = os.stat(self.tool_mod._state_dir()).st_mode & 0o777
        file_mode = os.stat(self.tool_mod._state_path(self.chat_id)).st_mode & 0o777
        self.assertEqual(dir_mode, 0o700)
        self.assertEqual(file_mode, 0o600)

    def test_state_records_owner(self):
        self.fake.add_file("f1", "a.png", created_at=1_700_000_100)
        tools = self._make_tools()

        async def run():
            await tools.video_batch_from_files(
                action="confirm", pattern="", seconds=10, __chat_id__=self.chat_id, __user__=self.user, __request__=object(), __model__={"id": "chat-model"},
            )

        asyncio.run(run())
        state = self.tool_mod._load_state(self.chat_id)
        self.assertEqual(state["owner_id"], "u1")



    def test_lost_job_does_not_stall_batch(self):
        self.fake.add_file("lost", "lost.png", created_at=1_700_000_100)
        self.fake.add_file("ok", "ok.png", created_at=1_700_000_200)
        state = self._state_for(["lost", "ok"])

        tools = self._make_tools(in_flight=2)
        orig_post = tools._post

        async def lost_post(base, headers, cookies, model, prompt, seconds, data_uri, ctype, filename):
            if filename == "lost.png":
                job_id = f"job-{self.post_count}"
                self.post_count += 1
                self.fake_jobs[job_id] = {"rounds_left": 10**9}
                return {"id": job_id}
            return await orig_post(base, headers, cookies, model, prompt, seconds, data_uri, ctype, filename)

        tools._post = lost_post
        tools.valves.job_deadline_seconds = 0.01
        tools.valves.max_job_requeues = 2

        self._run_batch(tools, state)

        f_lost, f_ok = state["files"]
        self.assertEqual(f_ok["status"], "done", "the healthy file completes despite the lost render")
        self.assertEqual(f_lost["status"], "failed")
        self.assertIn("lost render", f_lost["error"])
        # 1 initial + 2 re-queues
        self.assertEqual(self.post_count, 1 + 3, "lost job re-posted per the deadline policy")


if __name__ == "__main__":
    unittest.main()
