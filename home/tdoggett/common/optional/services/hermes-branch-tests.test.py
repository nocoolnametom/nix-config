#!/usr/bin/env python3
"""Tests for hermes-branch-tests.sh, against scratch git repos.

Run from the repo root:
    nix shell nixpkgs#python3 nixpkgs#git nixpkgs#bash nixpkgs#coreutils nixpkgs#gnutar -c \
        python3 home/tdoggett/common/optional/services/hermes-branch-tests.test.py

Offline: temp dirs only. Each scenario builds a repo with a main branch and a
card branch, then runs the script the way git_publish does on the worker.
"""

import os
import pathlib
import subprocess
import tempfile
import unittest
import unittest.mock

SCRIPT = pathlib.Path(__file__).with_name("hermes-branch-tests.sh")

PASSING = "import sys\nsys.exit(0)\n"
FAILING = "import sys\nprint('boom: expected 2, got 3')\nsys.exit(1)\n"

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


class BranchTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = pathlib.Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.write("README", "hi\n")
        self.write("tools/thing.sh", "echo 1\n")
        self.write("tools/thing.test.py", PASSING)
        self.write("other/other.test.py", FAILING)  # broken, never touched
        self.commit("main")
        self.git("checkout", "-q", "-b", "card")

    def tearDown(self):
        self._tmp.cleanup()

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            env={**os.environ, **GIT_ENV},
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def write(self, rel, text):
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def commit(self, msg):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", msg)

    def run_script(self):
        tip = (self.repo / ".git/refs/heads/card").read_text().strip()
        r = subprocess.run(
            ["bash", "-s", "--", str(self.repo), tip, "main"],
            input=SCRIPT.read_text(),
            capture_output=True,
            text=True,
            env={**os.environ, "HERMES_BRANCH_TEST_TIMEOUT": "60"},
        )
        return r.returncode, r.stdout

    def test_no_tests_next_to_changes(self):
        self.write("README", "changed\n")
        self.commit("docs")
        rc, out = self.run_script()
        self.assertEqual(rc, 0, out)
        self.assertIn("Tests: none next to the changed files", out)
        self.assertNotIn("other.test.py", out)

    def test_passing_test_next_to_change(self):
        self.write("tools/thing.sh", "echo 2\n")
        self.commit("change thing")
        rc, out = self.run_script()
        self.assertEqual(rc, 0, out)
        self.assertIn("PASS tools/thing.test.py", out)
        self.assertEqual(out.strip().splitlines()[-1], "Tests: 1 passed")

    def test_branch_breaks_existing_test(self):
        self.write("tools/thing.sh", "echo 2\n")
        self.write("tools/thing.test.py", FAILING)
        self.commit("break it")
        rc, out = self.run_script()
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL tools/thing.test.py", out)
        self.assertIn("boom: expected 2, got 3", out)  # the test's own output
        self.assertTrue(out.strip().endswith("1 FAILED"), out)

    def test_new_failing_test(self):
        self.write("tools/new.test.py", FAILING)
        self.commit("add a failing test")
        rc, out = self.run_script()
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL tools/new.test.py", out)

    def test_already_failing_on_base_is_not_counted(self):
        self.write("other/code.py", "x = 1\n")
        self.commit("touch other")
        rc, out = self.run_script()
        self.assertEqual(rc, 0, out)
        self.assertIn("ALREADY FAILING other/other.test.py", out)
        self.assertIn("1 already failing on the merge base", out)

    def test_already_failing_on_base_in_a_clone_owned_by_someone_else(self):
        # The shared clones belong to another user: git reads them only thanks to
        # safe.directory in the worker's own config.
        self.write("other/code.py", "x = 1\n")
        self.commit("touch other")
        config = pathlib.Path(self._tmp.name) / "gitconfig"
        config.write_text("[safe]\n\tdirectory = *\n")
        env = {"GIT_CONFIG_GLOBAL": str(config), "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}
        with unittest.mock.patch.dict(os.environ, env):
            rc, out = self.run_script()
        self.assertEqual(rc, 0, out)
        self.assertIn("ALREADY FAILING other/other.test.py", out)

    def test_uncommitted_fix_does_not_count(self):
        self.write("tools/thing.test.py", FAILING)
        self.commit("break it")
        self.write("tools/thing.test.py", PASSING)  # fixed, but not committed
        rc, out = self.run_script()
        self.assertEqual(rc, 1, out)

    def test_branch_behind_main_compares_with_merge_base(self):
        # main moves on and breaks the test; the card branch didn't touch it.
        self.git("checkout", "-q", "main")
        self.write("tools/thing.test.py", FAILING)
        self.commit("main breaks the test")
        self.git("checkout", "-q", "card")
        self.write("tools/thing.sh", "echo 3\n")
        self.commit("card change")
        rc, out = self.run_script()
        self.assertEqual(rc, 0, out)
        self.assertIn("PASS tools/thing.test.py", out)

    def test_time_budget_skips_remaining_tests(self):
        self.write("tools/slow.test.py", "import time\ntime.sleep(2)\n")
        self.write("tools/zz.test.py", FAILING)
        self.write("tools/thing.sh", "echo 2\n")
        self.commit("slow test first, failing one after")
        tip = self.git("rev-parse", "card")
        r = subprocess.run(
            ["bash", "-s", "--", str(self.repo), tip, "main"],
            input=SCRIPT.read_text(),
            capture_output=True,
            text=True,
            env={**os.environ, "HERMES_BRANCH_TEST_BUDGET": "1"},
        )
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("NOT RUN tools/zz.test.py", r.stdout)
        self.assertIn("not run (time budget)", r.stdout)

    def test_unparseable_python_refused_without_tests(self):
        # PR #36, 2026-12-19: literal "\\n" committed into a module, in a
        # worktree whose commit hook predated the parse check.
        self.write("lib/mod.py", "def f():\\n    return 1\\n")
        self.commit("literal newlines")
        rc, out = self.run_script()
        self.assertEqual(rc, 1, out)
        self.assertIn("DOES NOT PARSE lib/mod.py", out)
        self.assertNotIn(self._tmp.name, out)  # paths relative to the repo
        self.assertTrue(out.strip().endswith("1 file(s) DO NOT PARSE"), out)

    def test_unparseable_shell_refused_with_passing_tests(self):
        self.write("tools/thing.sh", "if true; then\n  echo 2\n")
        self.commit("missing fi")
        rc, out = self.run_script()
        self.assertEqual(rc, 1, out)
        self.assertIn("PASS tools/thing.test.py", out)
        self.assertIn("DOES NOT PARSE tools/thing.sh", out)

    def test_parseable_and_deleted_files_pass(self):
        self.write("lib/mod.py", "def f():\n    return 1\n")
        (self.repo / "tools/thing.sh").unlink()
        self.commit("good python, deleted script")
        rc, out = self.run_script()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("DOES NOT PARSE", out)

    def test_bad_revision_reports_could_not_run(self):
        r = subprocess.run(
            ["bash", "-s", "--", str(self.repo), "deadbeef", "main"],
            input=SCRIPT.read_text(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 3, r.stdout)


if __name__ == "__main__":
    unittest.main()
