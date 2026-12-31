"""Tests for guard.py: the memory stop, waiting for a free model slot, and the content check.
Offline; standard library only.

Run:
  python3 -I pkgs/build-cbz-summary/guard.test.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guard  # noqa: E402

# Lemonade's /health: dict or string entries; only chat models count.
names, limit = guard.loaded_models({"all_models_loaded": [
    {"model_name": "big-chat", "type": "llm"}, {"model_name": "embedder", "type": "embedding"}, "other-chat"],
    "max_models": {"llm": 2, "embedding": 2}})
assert names == ["big-chat", "other-chat"] and limit == 2, (names, limit)
assert guard.loaded_models({"status": "ok"}) == ([], None)


def gate(states, **kw):
    """A Gate whose /health answers come from states, one per check; returns (gate, log, sleeps)."""
    log, sleeps = [], []
    g = guard.Gate("http://x/api/v1/", "comic", share="free-slot", poll=7, log=log.append,
                   sleep=sleeps.append, **kw)
    answers = iter(states)

    def health():
        state = next(answers)
        if isinstance(state, Exception):
            raise state
        return {"all_models_loaded": [{"model_name": n, "type": "llm"} for n in state], "max_models": {"llm": 2}}
    g.health = health
    return g, log, sleeps


g, log, sleeps = gate([[], ["comic", "planner"], ["planner"]])
g(), g(), g()  # a free slot, our model loaded, one slot left: all go at once
assert not sleeps and not log, (sleeps, log)

# Both slots held by other models: wait (one message, not one per poll), then go.
g, log, sleeps = gate([["planner", "coder"], ["planner", "coder"], ["planner"]])
g()
assert sleeps == [7, 7], sleeps
assert log == ["waiting: the server has planner, coder loaded and no free slot",
               "resuming: the server has room again"], log

# Lemonade lists a registered model without the "user." its ID has in /models and requests:
# "user.comic" loaded beside another model is ours, not a reason to wait.
g, log, sleeps = gate([["planner", "comic"], ["planner", "user.comic"], ["planner", "coder"], []])
g.model = "user.comic"
g(), g()
assert not sleeps and not log, (sleeps, log)
g()  # two other models: still waits
assert sleeps == [7], sleeps

# The server can't be asked: go, and let the request itself fail and retry.
import urllib.error  # noqa: E402
g, log, sleeps = gate([urllib.error.URLError("down")])
g()
assert not sleeps
# share "always" never asks.
g, log, sleeps = gate([])
g.share = "always"
g()

# A ComfyUI on the model server's GPU: wait while it renders (whatever share says), then go.
for share in ("always", "free-slot"):
    g, log, sleeps = gate([[]], renders="http://comfy/")
    g.share = share
    busy = iter([True, True, False])
    g.rendering = lambda: next(busy)
    g()
    assert sleeps == [7, 7], (share, sleeps)
    assert log == ["waiting: http://comfy is rendering", "resuming: the server has room again"], log

# What its /queue answers mean; one that can't be asked isn't waited for.
import http.server  # noqa: E402
import json  # noqa: E402
import threading  # noqa: E402


class Queue(http.server.BaseHTTPRequestHandler):
    body = b""

    def do_GET(self):
        self.send_response(200 if self.path == "/queue" else 404)
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args):
        pass


server = http.server.HTTPServer(("127.0.0.1", 0), Queue)
threading.Thread(target=server.serve_forever, daemon=True).start()
g, log, sleeps = gate([], renders=f"http://127.0.0.1:{server.server_port}/")
for body, busy in ((json.dumps({"queue_running": [[1, "id", {}]], "queue_pending": []}), True),
                   (json.dumps({"queue_running": [], "queue_pending": []}), False), ("not json", False), ("[]", False)):
    Queue.body = body.encode()
    assert g.rendering() is busy, body
server.shutdown()
server.server_close()
assert g.rendering() is False

# Low memory stops the run with exit code 75 before any request.
with tempfile.NamedTemporaryFile("w", delete=False) as f:
    f.write("MemTotal:       65000000 kB\nMemAvailable:    3145728 kB\n")
assert abs(guard.mem_available_gib(f.name) - 3.0) < 1e-9
g, log, sleeps = gate([[]], min_free_gib=4, meminfo=f.name)
try:
    g()
    raise AssertionError("ran with too little memory")
except SystemExit as e:
    assert e.code == guard.EXIT_LOW_MEMORY, e.code
assert log and log[0].startswith("stopping: 3.0 GiB of memory available, below 4 GiB"), log
g, log, sleeps = gate([[]], min_free_gib=2, meminfo=f.name)
g()
os.remove(f.name)

# The content check: anything but a plain "no" flags the book.
summary = {"index": {"synopsis": "Two friends share tea.", "scenes": [{"pages": "1-3", "summary": "Tea."}]}}
seen = []


def answer(reply):
    def call(prompt, what):
        seen.append(prompt)
        return reply
    return call


ok = guard.content_check(summary, "ANN (host)", answer({"verdict": "no", "reason": "no match"}), "Check whether review is needed.")
assert ok == {"verdict": "no", "reason": "no match", "pages": "", "flagged": False}, ok
assert "Synopsis: Two friends share tea." in seen[0] and "[pages 1-3] Tea." in seen[0] and "ANN (host)" in seen[0]
for reply in ({"verdict": "yes", "reason": "x", "pages": "4"}, {"verdict": "Unclear"}, {"verdict": "maybe"}, {}):
    r = guard.content_check(summary, "", answer(reply), "Check whether review is needed.")
    assert r["flagged"] and r["verdict"] in ("yes", "unclear"), (reply, r)
assert "Check whether review is needed." in seen[0]
# A book with no story is judged by what its pages show; one with scenes, by the scenes.
page = {"page": "2", "panels": [{"setting": "a shop", "description": "A tea set.", "dialogue": [{"text": "Contents"}]}]}
seen.clear()
r = guard.content_check({"index": {"scenes": []}}, "", answer({"verdict": "yes"}), "Check whether review is needed.", [page])
assert r["flagged"] and '[page 2] a shop A tea set. "Contents"' in seen[0], seen
seen.clear()
guard.content_check(summary, "", answer({"verdict": "no"}), "Check whether review is needed.", [page])
assert "A tea set." not in seen[0], seen
# Without its question (the config's [check] prompt) the check refuses to run, never passes.
for q in ("", "  ", None):
    try:
        guard.content_check(summary, "", answer({"verdict": "no"}), q)
        raise AssertionError("content check ran without a question")
    except ValueError:
        pass
print("ok")
