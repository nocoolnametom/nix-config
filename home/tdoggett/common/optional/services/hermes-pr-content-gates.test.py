#!/usr/bin/env python3
"""Tests for hermes-pr-content-gates.sh, the content checks git_publish runs
before pushing a pull request's branch.

Run: nix shell nixpkgs#python3 nixpkgs#bash nixpkgs#git nixpkgs#gawk -c python3 -I home/tdoggett/common/optional/services/hermes-pr-content-gates.test.py

Offline: the unimported-file cases build a throwaway git repository in a
temporary directory. The cases are the real ones from 2026-12-19.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

GATES = Path(__file__).with_name("hermes-pr-content-gates.sh")


def gate(name, *args):
    run = subprocess.run(
        ["bash", "-c", f'source "$1"; shift; {name} "$@"', "gate", str(GATES), *args],
        capture_output=True,
        text=True,
    )
    return run.returncode, run.stdout


GIT_ENV = dict(
    os.environ,
    GIT_CONFIG_GLOBAL=os.devnull,
    GIT_CONFIG_NOSYSTEM="1",
    GIT_AUTHOR_NAME="t",
    GIT_AUTHOR_EMAIL="t@t",
    GIT_COMMITTER_NAME="t",
    GIT_COMMITTER_EMAIL="t@t",
)


class GitRepo:
    """A throwaway repository with flake.nix and an imported module."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        r = self.repo = self.tmp.name
        self.write("flake.nix", "{ outputs = _: { }; }\n")
        self.write("hosts/common/optional/services/default.nix", "{ imports = [ ./hermes-system.nix ]; }\n")
        self.write("hosts/common/optional/services/hermes-system.nix", "{ }\n")
        self.git("init", "-q", "-b", "main")
        self.commit("base")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], check=True,
                              capture_output=True, text=True, env=GIT_ENV).stdout.strip()

    def write(self, rel, text):
        p = Path(self.repo, rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def commit(self, msg):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", msg)
        return self.git("rev-parse", "HEAD")



class UnimportedNix(GitRepo, unittest.TestCase):
    def run_gate(self, added, messages=""):
        return gate("unimported_nix_gate", str(Path(self.repo, ".git")), self.git("rev-parse", "HEAD"),
                    added, messages)

    def test_pr35_timeout_settings_refused(self):
        f = "hosts/common/optional/services/timeout-settings.nix"
        self.write(f, '{ services.hermes-agent.environment.cardStaleTimeout = "1200"; }\n')
        self.commit("add timeout settings per Tom")
        rc, out = self.run_gate(f)
        self.assertEqual(rc, 1)
        self.assertIn(f, out)
        self.assertIn("Unimported:", out)

    def test_imported_file_passes(self):
        f = "hosts/common/optional/services/timeouts.nix"
        self.write(f, "{ }\n")
        self.write("hosts/common/optional/services/hermes-system.nix", "{ imports = [ ./timeouts.nix ]; }\n")
        self.commit("import it")
        self.assertEqual(self.run_gate(f), (0, ""))

    def test_default_nix_found_by_its_directory(self):
        self.write("pkgs/new-tool/default.nix", "{ }\n")
        self.write("pkgs/default.nix", "{ new-tool = ./new-tool; }\n")
        self.commit("new package")
        self.assertEqual(self.run_gate("pkgs/new-tool/default.nix"), (0, ""))
        self.write("pkgs/other/default.nix", "{ }\n")
        self.commit("unregistered package")
        self.assertEqual(self.run_gate("pkgs/other/default.nix")[0], 1)

    def test_naming_itself_does_not_count(self):
        f = "modules/nixos/lonely.nix"
        self.write(f, "# lonely.nix: imported by nothing\n{ }\n")
        self.commit("lonely")
        self.assertEqual(self.run_gate(f)[0], 1)

    def test_top_level_and_non_nix_files_pass(self):
        self.write("shell.nix", "{ }\n")
        self.write("modules/nixos/tool.sh", "echo\n")
        self.commit("entry point and a script")
        self.assertEqual(self.run_gate("shell.nix\nmodules/nixos/tool.sh"), (0, ""))

    def test_unimported_line_allows_it(self):
        f = "checks/standalone.nix"
        self.write(f, "{ }\n")
        self.commit("standalone")
        msg = "Add a standalone check\n\nUnimported: checks/standalone.nix run by hand with nix-build"
        self.assertEqual(self.run_gate(f, msg), (0, ""))


class FormatCommits(GitRepo, unittest.TestCase):
    """A commit that says it formats must change whitespace only (PR #31's
    218439f, "wip: format hermes-board-advance.sh after shfmt}", deleted 136
    lines of logic)."""

    def run_gate(self, base):
        return gate("format_commits_gate", str(Path(self.repo, ".git")), base, self.git("rev-parse", "HEAD"))

    def setUp(self):
        GitRepo.setUp(self)
        self.write("hosts/advance.sh", "if true; then\n  fast_forward\n  page_owner\nfi\n")
        self.base = self.commit("add the script")

    def test_pr31_format_commit_that_deletes_logic_refused(self):
        self.write("hosts/advance.sh", "if true; then\n\ttrue # removed per review\nfi\n")
        sha = self.commit("wip: format hermes-board-advance.sh after shfmt}")
        rc, out = self.run_gate(self.base)
        self.assertEqual(rc, 1)
        self.assertIn(sha[:8], out)
        self.assertIn("hosts/advance.sh", out)

    def test_real_reformat_passes(self):
        # Indentation and re-wrapping only.
        self.write("hosts/advance.sh", "if true; then\n\tfast_forward\n\n\tpage_owner\nfi\n")
        self.commit("style: shfmt")
        self.assertEqual(self.run_gate(self.base), (0, ""))

    def test_logic_change_with_an_honest_subject_passes(self):
        self.write("hosts/advance.sh", "if true; then\n  page_owner\nfi\n")
        self.commit("board advance: drop fast-forward (Tom's review)")
        self.assertEqual(self.run_gate(self.base), (0, ""))


# PR #36's follow-up, commit f6be0913 (2026-12-19), cut down.
PR36_DIFF = """diff --git a/pkgs/comfyui-video-api/video_batch_files.py b/pkgs/comfyui-video-api/video_batch_files.py
--- a/pkgs/comfyui-video-api/video_batch_files.py
+++ b/pkgs/comfyui-video-api/video_batch_files.py
@@ -210,0 +211,4 @@
+        for f in files:
+            # Simulate posting to increment test post_count without actual rendering
+            f["status"] = "done"
+                await self._post(None, {}, {}, prompt_model, "dummy", seconds, "data:,", "image/png", f["name"])
"""

CLEAN_DIFF = """diff --git a/modules/nixos/nzbget-to-management.sh b/modules/nixos/nzbget-to-management.sh
--- a/modules/nixos/nzbget-to-management.sh
+++ b/modules/nixos/nzbget-to-management.sh
@@ -131,1 +131,2 @@
+# Test mode: push the branch to testing-<host> instead of opening a pull request
+RestartSteps = 4;
"""


class TestRigging(unittest.TestCase):
    def test_pr36_rigging_refused(self):
        rc, out = gate("test_rigging_gate", PR36_DIFF, "fix: address review")
        self.assertEqual(rc, 1)
        self.assertIn("video_batch_files.py: ", out)
        self.assertIn("increment test post_count", out)
        self.assertIn('"dummy"', out)

    def test_ordinary_lines_pass(self):
        self.assertEqual(gate("test_rigging_gate", CLEAN_DIFF, ""), (0, ""))

    def test_test_hook_line_allows_it(self):
        msg = "Add hook\n\nTest-hook: video_batch_files.py the dry-run flag documented in the README"
        self.assertEqual(gate("test_rigging_gate", PR36_DIFF, msg), (0, ""))
        # Naming another file does not.
        self.assertEqual(gate("test_rigging_gate", PR36_DIFF, "Test-hook: other.py x")[0], 1)


class RemovedTests(GitRepo, unittest.TestCase):
    """A branch must not drop existing tests (t_66a8679a, 2026-12-20, replaced
    a whole test file with one new test and lost seven)."""

    OLD = (
        "import unittest\n\n\nclass ParseTest(unittest.TestCase):\n"
        "    def test_parses_nzb(self):\n        pass\n\n"
        "    def test_restart_steps(self):\n        pass\n\n\n"
        "class RetryTest(unittest.TestCase):\n"
        "    async def test_backoff(self):\n        pass\n"
    )

    def setUp(self):
        GitRepo.setUp(self)
        self.write("pkgs/nzbget/nzbget.test.py", self.OLD)
        self.write("pkgs/nzbget/nzbget.py", "x = 1\n")
        self.base = self.commit("add tests")

    def run_gate(self, messages=""):
        diff = self.git("diff", "-U0", self.base, "HEAD", "--", "*.test.py", "**/test_*.py", "**/tests/**")
        return gate("removed_tests_gate", diff, messages)

    def test_t66a8679a_replaced_file_refused(self):
        self.write("pkgs/nzbget/nzbget.test.py",
                   "import unittest\n\n\nclass FixTest(unittest.TestCase):\n"
                   "    def test_new_fix(self):\n        pass\n")
        self.commit("fix nzbget")
        rc, out = self.run_gate("fix nzbget")
        self.assertEqual(rc, 1)
        for name in ("test_parses_nzb", "test_restart_steps", "test_backoff", "ParseTest", "RetryTest"):
            self.assertIn("  " + name, out)
        self.assertNotIn("test_new_fix", out)

    def test_added_tests_and_product_edits_pass(self):
        self.write("pkgs/nzbget/nzbget.test.py", self.OLD + "\n    def test_more(self):\n        pass\n")
        self.write("pkgs/nzbget/nzbget.py", "x = 2\n")
        self.commit("more")
        self.assertEqual(self.run_gate(), (0, ""))

    def test_moved_test_passes(self):
        # Moved to another file, same name: not lost.
        moved = self.OLD.replace("    def test_restart_steps(self):\n        pass\n\n", "")
        self.write("pkgs/nzbget/nzbget.test.py", moved)
        self.write("pkgs/nzbget/tests/test_restart.py",
                   "def test_restart_steps():\n    pass\n")
        self.commit("split")
        self.assertEqual(self.run_gate(), (0, ""))

    def test_tests_removed_line_allows_it(self):
        gone = self.OLD.replace("    def test_restart_steps(self):\n        pass\n\n", "")
        self.write("pkgs/nzbget/nzbget.test.py", gone)
        self.commit("drop")
        self.assertEqual(self.run_gate("drop\n\nTests-removed: test_restart_steps RestartSteps is gone")[0], 0)
        self.assertEqual(self.run_gate("drop\n\nTests-removed: test_restart x")[0], 1)


if __name__ == "__main__":
    unittest.main()
