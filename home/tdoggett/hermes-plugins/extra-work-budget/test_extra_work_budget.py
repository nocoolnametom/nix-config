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
