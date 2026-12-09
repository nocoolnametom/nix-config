"""Tests for the no-progress-watchdog plugin.

Drives the plugin's hooks with fake turn sequences (progressing, stuck,
repeating) and checks each produces the expected outcome: a nudge on the
first violation, a run-stop with a clear reason on the second.

Run with: python -m pytest no-progress-watchdog/tests/  (or python -m unittest)
"""

import os
import sys
import unittest
from pathlib import Path

# Make the plugin importable as a module.
PLUGIN_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_DIR))

# The plugin only acts inside a dispatched card.
os.environ["HERMES_KANBAN_TASK"] = "t_test"
os.environ["HERMES_KANBAN_TITLE"] = "G1: No-progress watchdog"

import importlib
npw = importlib.import_module("__init__")


def _fresh():
    """Reset module state so each test starts clean."""
    npw._STATES.clear()
    importlib.reload(npw)
    os.environ["HERMES_KANBAN_TASK"] = "t_test"
    return npw


def _sim_turn(npw, session_id, tool_calls):
    """Simulate one turn: the model is called (pre_llm_call), then it makes
    tool calls, each producing a result (transform_tool_result). Returns the
    context injected by pre_llm_call (or None)."""
    pre = npw._on_pre_llm_call(session_id=session_id, user_message="Do the task.")
    for (tool, args, result, status) in tool_calls:
        npw._on_transform_tool_result(
            tool_name=tool, args=args, result=result,
            session_id=session_id, status=status,
        )
    return pre


class TestProgressing(unittest.TestCase):
    """A model that keeps making progress never trips the watchdog."""

    def test_new_output_every_turn(self):
        npw = _fresh()
        for i in range(10):
            # Each turn returns brand-new output and writes a file sometimes.
            pre = _sim_turn(
                npw, "s1",
                [("read_file", {"path": f"/f{i}"}, f"content-{i}", "ok")],
            )
            self.assertIsNone(pre, f"turn {i} should not inject context")
        state = npw._state("s1")
        self.assertFalse(state.nudged)
        self.assertFalse(state.blocked_reason)

    def test_file_writes_count_as_progress(self):
        npw = _fresh()
        for i in range(10):
            pre = _sim_turn(
                npw, "s2",
                [("write_file", {"path": f"/f{i}"}, "ok", "ok")],
            )
            self.assertIsNone(pre)
        self.assertFalse(npw._state("s2").nudged)


class TestStuckNoProgress(unittest.TestCase):
    """A model that reads the same thing over and over (no new output, no
    writes) trips the no-progress rule after N turns."""

    def test_nudges_then_stops(self):
        npw = _fresh()
        n = npw._config()["progress_free_turns"]
        results = []
        for i in range(n + 3):
            # Same output every turn, no writes -> no progress.
            pre = _sim_turn(
                npw, "s1",
                [("read_file", {"path": "/same"}, "same", "ok")],
            )
            results.append(pre)

        state = npw._state("s1")
        # The first nudge appears on the (n+1)-th pre_llm_call (after n
        # progress-free turns have been observed).
        nudge_indices = [i for i, p in enumerate(results) if p and "different approach" in p["context"]]
        stop_indices = [i for i, p in enumerate(results) if p and state.blocked_reason and "stopped this run" in p["context"]]
        self.assertTrue(any("going in circles" in r["context"] for r in results if r),
                        "expected a nudge at some point")
        # After the nudge and a further violation, the run is stopped with a reason.
        self.assertTrue(state.blocked_reason, "expected the run to be stopped")
        # Once stopped, further tool calls are blocked.
        blocked = npw._on_pre_tool_call(tool_name="read_file", args={"path": "/x"}, session_id="s1")
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked["action"], "block")
        self.assertIn("stopped this run", blocked["message"])

    def test_no_nudge_below_threshold(self):
        npw = _fresh()
        n = npw._config()["progress_free_turns"]
        for i in range(n - 1):
            pre = _sim_turn(npw, "s1", [("read_file", {"path": "/same"}, "same", "ok")])
            self.assertIsNone(pre, f"below threshold, turn {i} should not nudge")
        self.assertFalse(npw._state("s1").nudged)


class TestRepeating(unittest.TestCase):
    """The exact same (tool, args, output) K times in a row trips the repeat rule."""

    def test_repeated_call_nudges_then_stops(self):
        npw = _fresh()
        k = npw._config()["repeats"]
        # K identical calls in one turn -> nudge queued (delivered next pre_llm_call).
        _sim_turn(npw, "s1", [("terminal", {"command": "ls"}, "same-listing", "ok")] * k)
        # The nudge is delivered on the next pre_llm_call.
        pre = npw._on_pre_llm_call(session_id="s1", user_message="Do the task.")
        self.assertIsNotNone(pre)
        self.assertIn("repeated call", pre["context"])
        self.assertTrue(npw._state("s1").nudged)

        # The model repeats the identical call again -> second violation -> stop.
        _sim_turn(npw, "s1", [("terminal", {"command": "ls"}, "same-listing", "ok")] * k)
        pre2 = npw._on_pre_llm_call(session_id="s1", user_message="Do the task.")
        self.assertTrue(npw._state("s1").blocked_reason)
        self.assertIsNotNone(pre2)
        self.assertIn("stopped this run", pre2["context"])
        # Further tool calls are blocked.
        blocked = npw._on_pre_tool_call(tool_name="terminal", args={"command": "ls"}, session_id="s1")
        self.assertEqual(blocked["action"], "block")

    def test_different_output_breaks_repeat(self):
        npw = _fresh()
        k = npw._config()["repeats"]
        # k-1 identical, then a different output -> repeat counter resets.
        calls = [("terminal", {"command": "ls"}, f"listing-{i}", "ok") for i in range(k - 1)]
        calls.append(("terminal", {"command": "ls"}, "different", "ok"))
        _sim_turn(npw, "s1", calls)
        # One more identical to the last (different) output is only repeat #1.
        _sim_turn(npw, "s1", [("terminal", {"command": "ls"}, "different", "ok")])
        self.assertFalse(npw._state("s1").nudged)


class TestGating(unittest.TestCase):
    """The watchdog only acts inside a dispatched card."""

    def test_no_task_no_action(self):
        npw = _fresh()
        del os.environ["HERMES_KANBAN_TASK"]
        for i in range(10):
            pre = _sim_turn(npw, "s1", [("read_file", {"path": "/same"}, "same", "ok")])
            self.assertIsNone(pre)
        os.environ["HERMES_KANBAN_TASK"] = "t_test"

    def test_error_results_ignored(self):
        npw = _fresh()
        n = npw._config()["progress_free_turns"]
        for i in range(n + 2):
            pre = _sim_turn(npw, "s1", [("terminal", {"command": "x"}, "boom", "error")])
        # Errors are neither progress nor repeats, so no nudge fires from them.
        self.assertFalse(npw._state("s1").nudged)


if __name__ == "__main__":
    unittest.main()
