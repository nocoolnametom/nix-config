"""Offline tests for ask-profile, with a fake `hermes`.

Run: nix shell nixpkgs#python3 -c python3 home/tdoggett/hermes-plugins/ask-profile/test_ask_profile.py
"""

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

FAKE = f"""#!{sys.executable}
import json, os, pathlib, sys, time
d = pathlib.Path(sys.argv[0]).parent
(d / "call").write_text(json.dumps([sys.argv[1:], dict(os.environ)]))
mode = (d / "mode").read_text()
if mode == "slow": time.sleep(5)
if mode == "broken": sys.exit("no such model")
if mode == "silent": sys.exit(0)
print("Tea is a drink.\\nsession_id: is part of the answer here\\n\\nsession_id: local-abc123")
"""


class AskProfile(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        shutil.copy(Path(__file__).with_name("__init__.py"), self.dir / "ask.py")
        (self.dir / "hermes").write_text(FAKE)
        (self.dir / "hermes").chmod(0o755)
        self.mode("ok")
        self.log = self.dir / "logs" / "ask.jsonl"
        self.configure()
        spec = importlib.util.spec_from_file_location("ask", self.dir / "ask.py")
        self.ask = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.ask)
        environment = mock.patch.dict(os.environ, {"HERMES_PROFILE": "main", "HERMES_KANBAN_TASK": "t_1", "HERMES_HOME": "/other"})
        environment.start()
        self.addCleanup(environment.stop)

    def configure(self, timeout=60):
        (self.dir / "config.json").write_text(json.dumps({
            "command": str(self.dir / "hermes"), "hermes_home": "/home/example", "timeout_seconds": timeout,
            "targets": {"scholar": "looks things up"}, "log": str(self.log)}))

    def mode(self, mode):
        (self.dir / "mode").write_text(mode)

    def call(self, profile="scholar", question="What is tea?"):
        return json.loads(self.ask._handle({"profile": profile, "question": question}))

    def called(self):
        f = self.dir / "call"
        return json.loads(f.read_text()) if f.exists() else None

    def test_answers_and_logs(self):
        self.assertEqual(self.call(), {"profile": "scholar", "answer": "Tea is a drink.\nsession_id: is part of the answer here"})
        args, env = self.called()
        self.assertEqual(args[:5], ["-p", "scholar", "chat", "-Q", "-q"])
        self.assertTrue(args[5].endswith("Question: What is tea?"))
        self.assertEqual(env["HERMES_HOME"], "/home/example")
        self.assertNotIn("HERMES_KANBAN_TASK", env)
        self.assertNotIn("HERMES_PROFILE", env)
        entry = json.loads(self.log.read_text())
        self.assertEqual((entry["profile"], entry["ok"], entry["question"]), ("scholar", True, "What is tea?"))

    def test_only_listed_profiles_can_be_asked(self):
        for name in ("mail", "", "scholar ", "--help"):
            self.assertIn("Only these profiles", self.call(name)["error"])
        self.assertIsNone(self.called())

    def test_an_asked_profile_cannot_pass_it_on(self):
        os.environ[self.ask.MARKER] = "1"
        self.assertIn("answer it", self.call()["error"])
        self.assertIsNone(self.called())

    def test_empty_and_endless_questions_are_refused(self):
        for question in ("  ", "x" * (self.ask.MAX_QUESTION + 1)):
            self.assertIn("characters", self.call(question=question)["error"])
        self.assertIsNone(self.called())

    def test_failures_are_told_and_logged(self):
        self.mode("broken")
        self.assertIn("no such model", self.call()["error"])
        self.mode("silent")
        self.assertIn("no output", self.call()["error"])
        self.configure(timeout=1)
        self.mode("slow")
        self.assertIn("Make it a card", self.call()["error"])
        self.assertEqual([json.loads(line)["ok"] for line in self.log.read_text().splitlines()], [False] * 3)

    def test_registers_one_tool_with_the_allowed_names(self):
        ctx = mock.Mock()
        self.ask.register(ctx)
        schema = ctx.register_tool.call_args.kwargs["schema"]
        self.assertEqual(schema["parameters"]["properties"]["profile"]["enum"], ["scholar"])


if __name__ == "__main__":
    unittest.main()
