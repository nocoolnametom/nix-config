#!/usr/bin/env python3
"""Tests for hermes-pr-dropped-files.sh, the check git_publish runs before
updating an open pull request.

Run: nix shell nixpkgs#python3 nixpkgs#bash nixpkgs#git -c python3 -I home/tdoggett/common/optional/services/hermes-pr-dropped-files.test.py

Offline: the merge cases build a throwaway git repository in a temporary
directory and work out BEFORE/AFTER/MESSAGES with the same git commands
hermes-git-publish uses. No GitHub.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

GATE = Path(__file__).with_name("hermes-pr-dropped-files.sh")
SYSTEM = "hosts/common/optional/services/hermes-system.nix"
SCRIPT = "hosts/common/optional/services/hermes-board-advance.sh"


def gate(before, after, messages=""):
    run = subprocess.run(
        ["bash", "-c", 'source "$1"; shift; dropped_files_gate "$@"', "gate", str(GATE), before, after, messages],
        capture_output=True,
        text=True,
    )
    return run.returncode, run.stdout


class DroppedFilesGate(unittest.TestCase):
    def test_same_files_pass(self):
        self.assertEqual(gate(f"{SYSTEM}\n{SCRIPT}", f"{SCRIPT}\n{SYSTEM}"), (0, ""))

    def test_new_files_pass(self):
        self.assertEqual(gate(SCRIPT, f"{SCRIPT}\n{SYSTEM}"), (0, ""))

    def test_dropped_file_refused(self):
        # PR #31's merge card, 2026-12-19: hermes-system.nix taken from main.
        for message in ("Resolve hermes-system.nix conflict by taking upstream version",
                        "Merge origin/main into branch, resolve conflicts"):
            rc, out = gate(f"{SYSTEM}\n{SCRIPT}", SCRIPT, message)
            self.assertEqual(rc, 1, message)
            self.assertIn(SYSTEM, out)
            self.assertIn("Drops:", out)

    def test_drop_named_in_a_commit_message_passes(self):
        msg = "Revert the lock bump\n\nDrops: flake.lock (Tom asked to keep main's pin)"
        self.assertEqual(gate(f"flake.lock\n{SCRIPT}", SCRIPT, msg), (0, ""))
        # The line must name this file, not another one.
        self.assertEqual(gate(f"flake.lock\n{SCRIPT}", SCRIPT, "Drops: flake.nix")[0], 1)


# The user's own git config stays out: it may sign commits (waiting on a key
# touch) or set a different default branch.
GIT_ENV = dict(
    os.environ,
    GIT_CONFIG_GLOBAL=os.devnull,
    GIT_CONFIG_NOSYSTEM="1",
    GIT_AUTHOR_NAME="t",
    GIT_AUTHOR_EMAIL="t@t",
    GIT_COMMITTER_NAME="t",
    GIT_COMMITTER_EMAIL="t@t",
)


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True, env=GIT_ENV).stdout


class MergeTakesMainsSide(unittest.TestCase):
    """The case end to end: a pull request changes a file, main changes the
    same lines, and the merge keeps main's version."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        r = self.repo = self.tmp.name
        git(r, "init", "-q", "-b", "main")
        Path(r, "system.nix").write_text("a = 1;\n")
        git(r, "add", ".")
        git(r, "commit", "-qm", "base")
        git(r, "checkout", "-qb", "pr")
        Path(r, "system.nix").write_text("a = 2; # the pull request's wiring\n")
        Path(r, "script.sh").write_text("echo hi\n")
        git(r, "add", ".")
        git(r, "commit", "-qm", "pr")
        self.old_head = git(r, "rev-parse", "HEAD").strip()
        git(r, "checkout", "-q", "main")
        Path(r, "system.nix").write_text("a = 3; # main moved on\n")
        git(r, "commit", "-qam", "main")
        git(r, "checkout", "-q", "pr")

    def tearDown(self):
        self.tmp.cleanup()

    def check(self):
        r, old, new = self.repo, self.old_head, "HEAD"
        old_base = git(r, "merge-base", "main", old).strip()
        new_base = git(r, "merge-base", "main", new).strip()
        return gate(
            git(r, "diff", "--name-only", old_base, old),
            git(r, "diff", "--name-only", new_base, new),
            git(r, "log", "--format=%B", f"{old}..{new}"),
        )

    def merge(self, resolution):
        subprocess.run(["git", "-C", self.repo, "merge", "-q", "main"], capture_output=True, env=GIT_ENV)
        Path(self.repo, "system.nix").write_text(resolution)
        git(self.repo, "add", "system.nix")
        git(self.repo, "commit", "-qm", "Merge origin/main and resolve conflicts")

    def test_taking_mains_side_refused(self):
        self.merge("a = 3; # main moved on\n")
        rc, out = self.check()
        self.assertEqual(rc, 1)
        self.assertIn("system.nix", out)

    def test_keeping_both_passes(self):
        self.merge("a = 3; # main moved on\nb = 2; # the pull request's wiring\n")
        self.assertEqual(self.check(), (0, ""))


if __name__ == "__main__":
    unittest.main()
