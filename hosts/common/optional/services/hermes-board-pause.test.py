"""Tests for hermes-board-pause.sh: a board pause that deploys can't undo.

Run from the repo root (offline; a temporary pause file, a fixed clock):
  nix shell nixpkgs#python3 nixpkgs#bash nixpkgs#coreutils -c python3 hosts/common/optional/services/hermes-board-pause.test.py
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("hermes-board-pause.sh")
NOW = 1_800_000_000


class BoardPause(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "board-pause"

    def tearDown(self):
        self.tmp.cleanup()

    def run_pause(self, *args, now=NOW):
        env = dict(
            os.environ,
            HERMES_BOARD_PAUSE_FILE=str(self.file),
            HERMES_BOARD_PAUSE_NOW=str(now),
            TZ="UTC",
        )
        return subprocess.run(
            ["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True
        )

    def test_not_paused_without_a_file(self):
        self.assertEqual(self.run_pause("--active").returncode, 1)
        self.assertEqual(self.run_pause("status").stdout.strip(), "not paused")

    def test_duration_pauses_until_it_ends(self):
        r = self.run_pause("5h", "comic", "test")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(
            self.file.read_text().splitlines(), [str(NOW + 5 * 3600), "comic test"]
        )
        active = self.run_pause("--active", now=NOW + 5 * 3600 - 1)
        self.assertEqual(active.returncode, 0)
        self.assertIn("paused until", active.stdout)
        self.assertIn("(comic test)", active.stdout)

    def test_ended_pause_is_inactive_and_removed(self):
        self.run_pause("30m")
        self.assertEqual(self.run_pause("--active", now=NOW + 1800).returncode, 1)
        self.assertFalse(self.file.exists())

    def test_status_leaves_an_ended_pause_alone(self):
        self.run_pause("30m")
        r = self.run_pause("status", now=NOW + 3600)
        self.assertEqual(r.stdout.strip(), "not paused")
        self.assertTrue(self.file.exists())

    def test_on_pauses_until_resumed(self):
        self.run_pause("on")
        r = self.run_pause("--active", now=NOW + 365 * 86400)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), "paused until resumed")

    def test_off_resumes(self):
        self.run_pause("on")
        self.assertEqual(self.run_pause("off").returncode, 0)
        self.assertEqual(self.run_pause("--active").returncode, 1)

    def test_units(self):
        for arg, secs in [("90s", 90), ("30m", 1800), ("5h", 18000), ("2d", 172800)]:
            self.run_pause(arg)
            self.assertEqual(self.file.read_text().splitlines()[0], str(NOW + secs))

    def test_bad_arguments_change_nothing(self):
        for args in [(), ("5x",), ("h",), ("0h",), ("-5h",), ("soon",)]:
            r = self.run_pause(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertFalse(self.file.exists(), args)

    def test_unreadable_file_counts_as_paused(self):
        # Safer to hold the board than to dispatch on a file nobody can read.
        self.file.write_text("garbage\n")
        r = self.run_pause("--active")
        self.assertEqual(r.returncode, 0)
        self.assertIn("unreadable", r.stderr)


if __name__ == "__main__":
    unittest.main()
