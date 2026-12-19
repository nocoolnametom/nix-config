"""Tests for comfyui_video_api.py: segment planning, and the queue run against fake ComfyUI servers.

Run from the repo root (offline; a fake ffmpeg goes first on PATH):
  nix shell nixpkgs#python3 -c python3 pkgs/comfyui-video-api/comfyui_video_api.test.py
"""

import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("api", os.path.join(HERE, "comfyui_video_api.py"))
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)

# Writes its output file (the last argument) with what it was asked to do.
FAKE_FFMPEG = """#!/usr/bin/env python3
import sys
with open(sys.argv[-1], "w") as f:
    f.write("ffmpeg " + " ".join(sys.argv[1:-1]))
"""

CHAIN_MODEL = {
    "fps": 16,
    "maxSeconds": 7,
    "segmentSeconds": 5,
    "maxChainedSeconds": 30,
    "workflow": None,
    "imageWorkflow": {"1": {"class_type": "LoadImage", "inputs": {"image": "%IMAGE%", "text": "%PROMPT%"}},
                      "2": {"class_type": "Model", "inputs": {"model": "x"}}},
    "loraNodes": {"high": "2"},
    "promptLoras": [{"match": ["from behind"], "trigger": "sfbehind", "loras": {"high": "behind.safetensors"},
                     "strength": 0.5}],
    "promptSuffix": "Hold the look.",
}


class FakeComfy:
    """A ComfyUI server that finishes a prompt when told to."""

    def __init__(self):
        self.prompts = {}  # id -> {"graph", "done", "error"}
        self.uploads = []
        self.other_work = False  # a queue entry from some other client
        self.frees = []  # bodies of /free calls
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, body, ctype="application/json"):
                body = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/queue":
                    running = [[0, pid, {}] for pid, p in fake.prompts.items() if not p["done"]]
                    if fake.other_work:
                        running.append([0, "someone-else", {}])
                    return self.reply({"queue_running": running, "queue_pending": []})
                if self.path.startswith("/history/"):
                    pid = self.path.split("/")[-1]
                    p = fake.prompts.get(pid)
                    if not p or not p["done"]:
                        return self.reply({})
                    if p["error"]:
                        status = {"status_str": "error", "completed": False,
                                  "messages": [["execution_error", {"node_type": "KSampler", "exception_message": p["error"]}]]}
                        return self.reply({pid: {"status": status, "outputs": {}}})
                    outputs = {"9": {"images": [{"filename": f"{pid}.mp4", "subfolder": "video", "type": "output"}]}}
                    return self.reply({pid: {"status": {"status_str": "success", "completed": True}, "outputs": outputs}})
                if self.path.startswith("/view?"):
                    return self.reply(f"video {self.path}".encode(), "video/mp4")
                self.send_error(404)

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == "/upload/image":
                    fake.uploads.append(body)
                    return self.reply({"name": f"upload-{len(fake.uploads)}.png", "subfolder": ""})
                if self.path == "/free":
                    fake.frees.append(json.loads(body))
                    self.send_response(200)  # ComfyUI answers with an empty body
                    self.send_header("Content-Length", "0")
                    return self.end_headers()
                if self.path == "/prompt":
                    pid = f"p{len(fake.prompts) + 1}-{id(fake)}"
                    fake.prompts[pid] = {"graph": json.loads(body)["prompt"], "done": False, "error": None}
                    return self.reply({"prompt_id": pid, "node_errors": {}})
                self.send_error(404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def finish_all(self, error=None):
        for p in self.prompts.values():
            p["done"] = True
            p["error"] = error

    def running(self):
        return [pid for pid, p in self.prompts.items() if not p["done"]]


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8 + (1152).to_bytes(4, "big") + (912).to_bytes(4, "big") + b"rest"


class Planning(unittest.TestCase):
    def plan(self, prompt, seconds, model=CHAIN_MODEL):
        return api.plan_segments(prompt, seconds, model)

    def test_short_videos_are_one_segment(self):
        self.assertEqual(self.plan("walks", 5), [("walks", 5)])
        self.assertEqual(self.plan("walks", 7), [("walks", 7)])

    def test_longer_videos_chain_five_second_segments(self):
        self.assertEqual(self.plan("walks", 10), [("walks", 5)] * 2)
        self.assertEqual(len(self.plan("walks", 30)), 6)

    def test_beats_spread_over_the_segments_after_the_shared_text(self):
        plan = self.plan("In a park.\n[1] waves\n[2] sits\n[3] sleeps", 30)
        self.assertEqual([p for p, _ in plan], ["In a park.\nwaves"] * 2 + ["In a park.\nsits"] * 2 + ["In a park.\nsleeps"] * 2)

    def test_each_beat_gets_a_segment_even_when_short(self):
        self.assertEqual(self.plan("[1] waves\n[2] sits", 6), [("waves", 3), ("sits", 3)])

    def test_too_long_is_refused(self):
        with self.assertRaises(api.ApiError):
            self.plan("walks", 31)

    def test_without_chains_beats_play_in_one_piece(self):
        model = {**CHAIN_MODEL, "maxChainedSeconds": None}
        self.assertEqual(self.plan("Park. [1] waves\n[2] sits", 5, model), [("Park. waves sits", 5)])
        with self.assertRaises(api.ApiError):
            self.plan("walks", 10, model)

    def test_loras_and_suffix_follow_each_segment(self):
        prompt, rule = api.finish_prompt(CHAIN_MODEL, "he takes her from behind")
        self.assertEqual(prompt, "sfbehind, he takes her from behind Hold the look.")
        self.assertEqual(rule, {"loras": {"high": "behind.safetensors"}, "strength": 0.5})


class Servers(unittest.TestCase):
    """Two fake ComfyUI servers, a fake ffmpeg and an empty state directory."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        bin_dir = os.path.join(self.tmp.name, "bin")
        os.makedirs(bin_dir)
        with open(os.path.join(bin_dir, "ffmpeg"), "w") as f:
            f.write(FAKE_FFMPEG)
        os.chmod(os.path.join(bin_dir, "ffmpeg"), 0o755)
        self.old_path = os.environ["PATH"]
        os.environ["PATH"] = bin_dir + os.pathsep + self.old_path
        self.fast, self.slow = FakeComfy(), FakeComfy()
        self.config = {"comfyuiUrls": [self.fast.url, self.slow.url], "overflowUrls": [], "models": {"wan": CHAIN_MODEL},
                       "stateDir": os.path.join(self.tmp.name, "state")}
        self.store = api.Store(self.config["stateDir"])
        self.scheduler = api.Scheduler(self.config, self.store)

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        self.fast.server.shutdown()
        self.slow.server.shutdown()
        self.tmp.cleanup()

    def submit(self, prompt, seconds):
        return api.create_video(self.config, self.store,
                                {"model": "wan", "prompt": prompt, "seconds": str(seconds)},
                                {"input_reference": (PNG, "image/png")})


class Queue(Servers):
    def test_chain_runs_segment_after_segment_and_joins_them(self):
        job = self.submit("Office.\n[1] he takes her from behind\n[2] he stops and holds still", 10)
        self.assertEqual(job["seconds"], "10")
        self.assertEqual(job["status"], "queued")
        self.scheduler.tick()
        self.assertEqual(len(self.fast.running()), 1)  # only the first segment can start
        self.assertIn(PNG, self.fast.uploads[0])  # from the start image
        graph = self.fast.prompts[self.fast.running()[0]]["graph"]
        self.assertEqual(graph["1"]["inputs"]["text"], "sfbehind, Office.\nhe takes her from behind Hold the look.")
        self.assertEqual(graph["prompt-lora-high"]["inputs"]["lora_name"], "behind.safetensors")
        self.assertEqual(graph["2"]["inputs"]["model"], ["prompt-lora-high", 0])

        self.fast.finish_all()
        self.scheduler.tick()  # segment 1 lands; its last frame starts segment 2
        self.assertIn(b"-sseof -0.5", self.fast.uploads[1])
        graph = self.fast.prompts[self.fast.running()[0]]["graph"]
        self.assertNotIn("prompt-lora-high", graph)  # the second beat names no position
        self.assertEqual(api.public(self.store.get(job["id"]))["progress"], 75)

        self.fast.finish_all()
        self.scheduler.tick()
        done = self.store.get(job["id"])
        self.assertEqual(done["status"], "completed")
        body, ctype = api.video_content(self.config, self.store, job["id"])
        self.assertIn(b"concat=n=2", body)
        self.assertIn(b"trim=start_frame=1", body)
        self.assertEqual(ctype, "video/mp4")

    def test_each_idle_server_takes_the_oldest_ready_work(self):
        first = self.submit("waves", 10)
        second = self.submit("sits", 5)
        self.fast.other_work = True  # someone else's image is rendering there
        self.scheduler.tick()
        self.assertEqual(len(self.fast.running()), 0)
        self.assertEqual(len(self.slow.running()), 1)
        self.assertEqual(self.store.get(first["id"])["segments"][0]["server"], self.slow.url)
        self.fast.other_work = False
        self.scheduler.tick()
        self.assertEqual(self.store.get(second["id"])["segments"][0]["server"], self.fast.url)

    def test_jobs_survive_a_restart(self):
        job = self.submit("waves", 10)
        self.scheduler.tick()
        store = api.Store(self.config["stateDir"])  # a new process
        self.fast.finish_all()
        api.Scheduler(self.config, store).tick()
        self.assertEqual(store.get(job["id"])["segments"][0]["status"], "done")
        self.assertEqual(store.get(job["id"])["segments"][1]["status"], "running")

    def test_a_segment_comfyui_lost_is_queued_again(self):
        job = self.submit("waves", 5)
        self.scheduler.tick()
        self.fast.prompts.clear()  # ComfyUI restarted
        self.fast.other_work = True
        for _ in range(3):
            self.scheduler.tick()
        segment = self.store.get(job["id"])["segments"][0]
        self.assertEqual(segment["server"], self.slow.url)
        self.assertEqual(segment["status"], "running")

    def test_a_failed_segment_fails_the_job(self):
        job = self.submit("waves", 10)
        self.scheduler.tick()
        self.fast.finish_all(error="out of memory")
        self.scheduler.tick()
        failed = api.public(self.store.get(job["id"]))
        self.assertEqual(failed["status"], "failed")
        self.assertIn("out of memory", failed["error"]["message"])

    def test_jobs_started_before_the_queue_are_found_in_comfyui(self):
        # A ComfyUI prompt id, as the service handed out before it kept its own queue.
        self.slow.prompts["old-prompt"] = {"graph": {}, "done": False, "error": None}
        self.assertEqual(api.get_video(self.config, self.store, "old-prompt")["status"], "in_progress")
        self.slow.finish_all()
        self.assertEqual(api.get_video(self.config, self.store, "old-prompt")["status"], "completed")
        body, _ = api.video_content(self.config, self.store, "old-prompt")
        self.assertIn(b"old-prompt.mp4", body)
        with self.assertRaises(api.ApiError):
            api.get_video(self.config, self.store, "nobody-knows-this")
        with self.assertRaises(api.ApiError):
            api.get_video(self.config, self.store, "video_0123")

    def test_finished_jobs_are_deleted_after_keep_hours(self):
        job = self.submit("waves", 5)
        self.scheduler.tick()
        self.fast.finish_all()
        self.scheduler.tick()
        self.config["keepHours"] = 0
        self.scheduler.cleanup()
        self.assertIsNone(self.store.get(job["id"]))


class Overflow(Servers):
    """The second server ("slow") only helps out when work has waited too long."""

    def setUp(self):
        super().setUp()
        self.config.update(comfyuiUrls=[self.fast.url], overflowUrls=[self.slow.url], overflowAfterMinutes=30)
        self.scheduler = api.Scheduler(self.config, self.store)

    def wait_minutes(self, job, minutes):
        job = self.store.get(job["id"])
        for segment in job["segments"]:
            if "readySince" in segment:
                segment["readySince"] -= 60 * minutes
        self.store.save(job)

    def test_overflow_waits_until_work_has_waited_long_enough(self):
        self.submit("waves", 5)
        second = self.submit("sits", 5)
        self.scheduler.tick()
        self.assertEqual(len(self.fast.running()), 1)
        self.assertEqual(self.slow.running(), [])  # the second job has only just arrived
        self.wait_minutes(second, 29)
        self.scheduler.tick()
        self.assertEqual(self.slow.running(), [])
        self.wait_minutes(second, 2)
        self.scheduler.tick()
        self.assertEqual(self.store.get(second["id"])["segments"][0]["server"], self.slow.url)

    def test_overflow_carries_on_a_chain_it_started(self):
        self.submit("waves", 5)
        chain = self.submit("sits", 10)
        self.wait_minutes(chain, 31)
        self.scheduler.tick()
        self.slow.finish_all()
        self.scheduler.tick()  # its second part is fresh, but the slow server has the chain
        segments = self.store.get(chain["id"])["segments"]
        self.assertEqual((segments[1]["status"], segments[1]["server"]), ("running", self.slow.url))

    def test_idle_overflow_server_unloads_its_models(self):
        self.scheduler.tick()  # at start, in case it still holds them from before a restart
        self.assertEqual(self.slow.frees, [{"unload_models": True, "free_memory": True}])
        self.scheduler.tick()
        self.assertEqual(len(self.slow.frees), 1)
        self.submit("waves", 5)
        job = self.submit("sits", 5)
        self.wait_minutes(job, 31)
        self.scheduler.tick()
        self.assertEqual(len(self.slow.frees), 1)  # not while it works
        self.slow.finish_all()
        self.scheduler.tick()
        self.assertEqual(self.store.get(job["id"])["status"], "completed")
        self.assertEqual(len(self.slow.frees), 2)
        self.fast.finish_all()
        self.scheduler.tick()
        self.assertEqual(len(self.fast.frees), 0)  # the main server keeps its models


if __name__ == "__main__":
    unittest.main(verbosity=2, argv=[sys.argv[0]])
