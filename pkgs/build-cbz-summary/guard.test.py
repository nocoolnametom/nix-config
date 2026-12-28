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
summary = {"index": {"synopsis": "Two adults share tea.", "scenes": [{"pages": "1-3", "summary": "Tea."}]}}
seen = []


def answer(reply):
    def call(prompt, what):
        seen.append(prompt)
        return reply
    return call


ok = guard.content_check(summary, "ANN (host)", answer({"minor": "no", "reason": "adults"}), "Check one thing: whether anyone is under 18.")
assert ok == {"minor": "no", "reason": "adults", "pages": "", "flagged": False}, ok
assert "Synopsis: Two adults share tea." in seen[0] and "[pages 1-3] Tea." in seen[0] and "ANN (host)" in seen[0]
for reply in ({"minor": "yes", "reason": "x", "pages": "4"}, {"minor": "Unclear"}, {"minor": "maybe"}, {}):
    r = guard.content_check(summary, "", answer(reply), "Check one thing: whether anyone is under 18.")
    assert r["flagged"] and r["minor"] in ("yes", "unclear"), (reply, r)
assert "Check one thing: whether anyone is under 18." in seen[0]
# Without its question (the config's [check] prompt) the check refuses to run, never passes.
for q in ("", "  ", None):
    try:
        guard.content_check(summary, "", answer({"minor": "no"}), q)
        raise AssertionError("content check ran without a question")
    except ValueError:
        pass
print("ok")
