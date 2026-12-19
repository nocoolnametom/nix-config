#!/usr/bin/env python3
"""Tests for extra-work-budget's remote-command guard (no Hermes needed).

Run: python3 -I home/tdoggett/hermes-plugins/extra-work-budget/test_extra_work_budget.py
"""

import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("ewb", Path(__file__).with_name("__init__.py"))
ewb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ewb)


def run(command, session):
    return ewb._on_pre_tool_call("terminal", {"command": command}, session_id=session)


def deploy(host, session, ok=True):
    result = json.dumps({"result": "Pushed"} if ok else {"error": "refused"})
    ewb._on_transform_tool_result("git_test_deploy", {"host": host}, result, session_id=session)


class SpentBudget(unittest.TestCase):
    """A worker whose budget is used up must still be able to hand off the card:
    on 2026-12-18 run 727 of t_b80b0f25 had kanban_block refused, so its report
    never reached the board and the run was recorded as a crash."""

    def setUp(self):
        ewb._sessions.clear()
        state = ewb._state("s")
        ewb._start_budget(state, "fallback", 1)
        state["used"] = 1

    def test_board_handoff_allowed(self):
        for tool in ("kanban_block", "kanban_complete", "kanban_request_review", "kanban_comment"):
            self.assertIsNone(ewb._on_pre_tool_call(tool, {}, session_id="s"), tool)

    def test_other_tools_still_refused(self):
        self.assertEqual(run("nix eval .#foo", "s")["action"], "block")


class ClosedCard(unittest.TestCase):
    """After kanban_complete the run should stop: on 2026-12-18 t_3869ffab's
    worker completed, then called fix_done, got 25 more calls and spent 10+
    minutes writing a report nobody reads while holding an Inkling slot."""

    def setUp(self):
        ewb._sessions.clear()

    def close(self, ok=True):
        result = json.dumps({"ok": True} if ok else {"error": "refused"})
        return ewb._on_transform_tool_result("kanban_complete", {}, result, session_id="s")

    def test_complete_closes_the_run(self):
        self.assertIn("Reply with one line", self.close())
        self.assertEqual(run("git status", "s")["action"], "block")
        self.assertEqual(ewb._on_pre_tool_call("read_file", {"path": "x"}, session_id="s")["action"], "block")
        self.assertIn("closed", json.loads(ewb._handle_fix_done({}, session_id="s"))["result"])

    def test_board_calls_still_allowed_after_close(self):
        self.close()
        self.assertIsNone(ewb._on_pre_tool_call("kanban_comment", {}, session_id="s"))

    def test_failed_complete_does_not_close(self):
        self.close(ok=False)
        self.assertIsNone(run("git status", "s"))


class RemoteGuard(unittest.TestCase):
    def setUp(self):
        os.environ.pop("AGENT_WORKER_TEST_TARGETS", None)
        ewb._sessions.clear()

    def test_ssh_refused_without_deploy(self):
        self.assertEqual(run("ssh smeagol journalctl -u comin", "s")["action"], "block")

    def test_ssh_to_deployed_host_allowed(self):
        deploy("smeagol", "s")
        self.assertIsNone(run("ssh smeagol 'journalctl -u comin --since -30min'", "s"))
        self.assertIsNone(run("sleep 60 && ssh -o BatchMode=yes agent@smeagol comin status", "s"))

    def test_failed_deploy_grants_nothing(self):
        deploy("smeagol", "s", ok=False)
        self.assertEqual(run("ssh smeagol true", "s")["action"], "block")

    def test_other_host_refused(self):
        deploy("smeagol", "s")
        self.assertEqual(run("ssh feanor true", "s")["action"], "block")
        self.assertEqual(run("ssh smeagol true; ssh feanor true", "s")["action"], "block")

    def test_jump_and_proxy_refused(self):
        deploy("smeagol", "s")
        self.assertEqual(run("ssh -J feanor smeagol true", "s")["action"], "block")
        self.assertEqual(run("ssh -o ProxyCommand=nc smeagol true", "s")["action"], "block")

    def test_other_remote_tools_still_refused(self):
        deploy("smeagol", "s")
        self.assertEqual(run("ssh smeagol true && curl http://example", "s")["action"], "block")
        self.assertEqual(run("scp x smeagol:/tmp", "s")["action"], "block")

    def test_grant_is_per_session(self):
        deploy("smeagol", "a")
        self.assertEqual(run("ssh smeagol true", "b")["action"], "block")

    def test_local_commands_untouched(self):
        self.assertIsNone(run("ssh-keygen -l -f key.pub", "s"))


if __name__ == "__main__":
    sys.exit(unittest.main())
