"""Tests for the read-budget plugin (fake tool calls, no Hermes needed).

Run: python3 -I home/tdoggett/hermes-plugins/read-budget/test_read_budget.py

Legacy mode (the pre-fix, unlimited-re-read behavior):
  READ_BUDGET_LEGACY_MODE=1 python3 -I .../test_read_budget.py
  runs the same suite against a plugin with the caps removed, so the
  budget tests fail there exactly as the old behavior allowed.
"""

import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("rb", Path(__file__).with_name("__init__.py"))
rb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rb)

LEGACY = os.environ.get("READ_BUDGET_LEGACY_MODE") == "1"
if LEGACY:
    # The old, unlimited behavior: no per-path cap, no distinct/total budget.
    rb.DISTINCT_PRE_EDIT_BUDGET = 100_000
    rb.TOTAL_BUDGET = 100_000
    rb.MAX_PER_PATH = 100_000


def read_file(path, session="s"):
    return rb._on_pre_tool_call("read_file", {"path": path}, session_id=session)


def read_cmd(command, session="s"):
    return rb._on_pre_tool_call("terminal", {"command": command}, session_id=session)


def edit(path, session="s", ok=True):
    result = json.dumps({"result": "ok"} if ok else {"error": "boom"})
    rb._on_transform_tool_result("patch", {"path": path}, result, session_id=session)


def transform(path, session="s", tool="read_file"):
    # Simulate the tool result of a read; catches the reminder note.
    return rb._on_transform_tool_result(
        tool, {"path": path} if tool == "read_file" else {"command": f"cat {path}"},
        json.dumps({"result": "..."}), session_id=session
    )


class ReadBudget(unittest.TestCase):
    def setUp(self):
        rb._sessions.clear()

    def test_first_read_allowed(self):
        self.assertIsNone(read_file("/repo/a.nix"))

    def test_second_read_allowed_with_reminder(self):
        self.assertIsNone(read_file("/repo/a.nix"))
        self.assertIsNone(read_file("/repo/a.nix"))
        note = transform("/repo/a.nix")
        self.assertIsNotNone(note)
        self.assertIn("2nd read", note)

    def test_third_read_blocked(self):
        read_file("/repo/a.nix")
        read_file("/repo/a.nix")
        blocked = read_file("/repo/a.nix")
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked["action"], "block")
        self.assertIn("plan", blocked["message"].lower())

    def test_distinct_budget_before_first_edit(self):
        for i in range(12):
            self.assertIsNone(read_file(f"/repo/f{i}.nix"))
        blocked = read_file("/repo/f12.nix")
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked["action"], "block")

    def test_total_budget_blocks(self):
        # First edit lifts the distinct-file budget, so the 20-read total
        # budget is what trips.
        edit("/repo/seed.nix")
        for i in range(20):
            self.assertIsNone(read_file(f"/repo/g{i}.nix"))
        blocked = read_file("/repo/g20.nix")
        self.assertIsNotNone(blocked)

    def test_distinct_budget_lifted_after_first_edit(self):
        for i in range(12):
            read_file(f"/repo/h{i}.nix")
        edit("/repo/h0.nix")  # first edit
        # Distinct budget was only for pre-first-edit: new distinct file allowed.
        self.assertIsNone(read_file("/repo/new.nix"))

    def test_re_read_allowed_after_edit_of_same_file(self):
        read_file("/repo/a.nix")
        read_file("/repo/a.nix")
        edit("/repo/a.nix")
        self.assertIsNone(read_file("/repo/a.nix"))

    def test_failed_edit_does_not_reset_counter(self):
        read_file("/repo/a.nix")
        read_file("/repo/a.nix")
        edit("/repo/a.nix", ok=False)
        blocked = read_file("/repo/a.nix")
        self.assertIsNotNone(blocked)

    def test_different_files_count_separately(self):
        read_file("/repo/a.nix")
        read_file("/repo/b.nix")
        read_file("/repo/a.nix")
        self.assertIsNone(read_file("/repo/b.nix"))  # b never hit the per-path cap
        self.assertEqual(read_file("/repo/a.nix")["action"], "block")  # a did

    def test_terminal_cat_and_sed_count(self):
        self.assertIsNone(read_cmd("cat /repo/x.nix"))
        self.assertIsNone(read_cmd("sed -n '1,10p' /repo/x.nix"))
        blocked = read_cmd("cat /repo/x.nix")
        self.assertIsNotNone(blocked)

    def test_terminal_multiple_files_each_counts(self):
        # One cat of two files counts both paths once each; a re-read of y
        # (its 2nd read) is allowed, only the 3rd would be refused.
        self.assertIsNone(read_cmd("cat /repo/y.nix /repo/z.nix"))
        self.assertIsNone(read_cmd("cat /repo/y.nix"))
        blocked = read_cmd("cat /repo/y.nix")
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked["action"], "block")

    def test_env_assignment_segment_is_skipped(self):
        self.assertIsNone(read_cmd("FOO=bar cat /repo/w.nix"))

    def test_regression_no_unlimited_reread(self):
        # The old unlimited-re-read behavior allowed the 3rd read of a file;
        # the new plugin must refuse it. (In legacy mode this is exactly the
        # assertion that fails.)
        self.assertIsNone(read_file("/repo/r.nix"))
        self.assertIsNone(read_file("/repo/r.nix"))
        self.assertEqual(read_file("/repo/r.nix")["action"], "block")
    def test_30_iteration_edit_and_reread_loop(self):
        # Perform 30 edit+read cycles on distinct files to ensure counters reset each time.
        for i in range(30):
            path = f"/repo/loop{i}.nix"
            edit(path)  # successful edit resets budgets
            # After edit, two reads are allowed, third blocked.
            self.assertIsNone(read_file(path))
            self.assertIsNone(read_file(path))
            blocked = read_file(path)
            self.assertIsNotNone(blocked)
            self.assertEqual(blocked["action"], "block")


if __name__ == "__main__":
    sys.exit(unittest.main())
