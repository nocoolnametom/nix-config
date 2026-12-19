#!/usr/bin/env python3
"""Tests for hermes-pr-reply-gate.sh, the check git_pr_reply runs before posting.

Run: nix shell nixpkgs#python3 nixpkgs#bash -c python3 -I home/tdoggett/common/optional/services/hermes-pr-reply-gate.test.py

Offline: it sources the gate into bash and calls reply_gate with the values
hermes-git-publish would pass. No git, no GitHub.
"""

import subprocess
import unittest
from pathlib import Path

GATE = Path(__file__).with_name("hermes-pr-reply-gate.sh")
TIP = "a" * 40
OTHER = "b" * 40


def gate(dirty="", tip=TIP, head=TIP, ahead="no", pr_head=TIP):
    run = subprocess.run(
        ["bash", "-c", 'source "$1"; shift; reply_gate "$@"', "gate", str(GATE), dirty, tip, head, ahead, pr_head],
        capture_output=True,
        text=True,
    )
    return run.returncode, run.stdout


class ReplyGate(unittest.TestCase):
    def test_published_and_clean_may_reply(self):
        self.assertEqual(gate(), (0, ""))

    def test_uncommitted_changes_refused(self):
        # PR #38's follow-up, 2026-12-19: five "fixed" replies, edits uncommitted.
        rc, out = gate(dirty=" M modules/nixos/stash-video-conversion.nix")
        self.assertEqual(rc, 1)
        self.assertIn("uncommitted", out)
        self.assertIn("stash-video-conversion.nix", out)

    def test_unpublished_commit_refused(self):
        rc, out = gate(tip=OTHER, head=OTHER, pr_head=TIP)
        self.assertEqual(rc, 1)
        self.assertIn("git_publish", out)

    def test_detached_commits_refused(self):
        rc, out = gate(head=OTHER, ahead="yes")
        self.assertEqual(rc, 1)
        self.assertIn("detached HEAD", out)

    def test_missing_pr_head_refused(self):
        rc, _ = gate(pr_head="")
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
