#!/usr/bin/env python3
"""Tests for hermes-pr-reply-gate.sh, the checks git_pr_reply runs before posting.

Run: nix shell nixpkgs#python3 nixpkgs#bash -c python3 -I home/tdoggett/common/optional/services/hermes-pr-reply-gate.test.py

Offline: it sources the gate into bash and calls reply_gate with the values
hermes-git-publish would pass (reply_gate and reply_file_gate). No git, no GitHub.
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


def file_gate(reply, path, comment, changed):
    run = subprocess.run(
        ["bash", "-c", 'source "$1"; shift; reply_file_gate "$@"', "gate", str(GATE), reply, path, comment, changed],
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


class ReplyFileGate(unittest.TestCase):
    """2026-12-19: PR #39's follow-up replied "fixed (commit 7772b5c)" to four
    comments on hermes-board-follow-up.sh; 7772b5c changed only
    hermes-board-watch.nix."""

    FOLLOW_UP = "hosts/common/optional/services/hermes-board-follow-up.sh"
    WATCH = "home/tdoggett/common/optional/services/hermes-board-watch.nix"

    def test_fixed_reply_without_a_change_to_the_file_refused(self):
        rc, out = file_gate(
            "Now selects the latest blocked event for fallback reason (commit 7772b5c).",
            self.FOLLOW_UP,
            "The fallback reads the last event, not the last blocked event.",
            self.WATCH,
        )
        self.assertEqual(rc, 1)
        self.assertIn(self.FOLLOW_UP, out)
        self.assertIn("No change:", out)

    def test_change_to_the_commented_file_passes(self):
        self.assertEqual(file_gate("Fixed in abc1234.", self.FOLLOW_UP, "x", f"{self.WATCH}\n{self.FOLLOW_UP}"), (0, ""))

    def test_change_to_a_file_the_comment_names_passes(self):
        # PR #35: Copilot, on hermes-board-watch.nix, asked for the change in hermes-system.nix.
        comment = ("This sets IDLE_LIMIT only on the user unit. The active system unit in "
                   "`hosts/common/optional/services/hermes-system.nix:763-777` runs the shared script without it.")
        changed = "hosts/common/optional/services/hermes-system.nix"
        self.assertEqual(file_gate("Fixed: added it to the system unit.", self.WATCH, comment, changed), (0, ""))

    def test_no_change_reply_passes(self):
        self.assertEqual(file_gate("No change: the check is already correct because ...", self.FOLLOW_UP, "x", ""), (0, ""))
        self.assertEqual(file_gate("  no change - intended, see the SOUL", self.FOLLOW_UP, "x", ""), (0, ""))

    def test_general_comment_or_unknown_history_passes(self):
        self.assertEqual(file_gate("Fixed.", "", "x", ""), (0, ""))
        self.assertEqual(file_gate("Fixed.", self.FOLLOW_UP, "x", "unknown"), (0, ""))


if __name__ == "__main__":
    unittest.main()
