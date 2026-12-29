"""Tests for hermes-scouting-videos.sh, which queues the next scouting video.

Run: nix shell nixpkgs#python3 nixpkgs#bash nixpkgs#jq nixpkgs#coreutils nixpkgs#gnugrep -c python3 -I hosts/common/optional/services/hermes-scouting-videos.test.py

Offline, in a temporary directory, with a fake `hermes` first on PATH that
lists a board from a file and records each card it is asked to create.
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("hermes-scouting-videos.sh")

FAKE = """#!/usr/bin/env bash
set -eu
root={root}
if [ "$1 $2" = "kanban list" ]; then cat "$root/board.json"; exit 0; fi
[ "$1 $2" = "kanban create" ] || exit 2
count=$(($(cat "$root/count") + 1))
[ "$count" -le "$(cat "$root/limit")" ] || exit 1
echo "$count" >"$root/count"
jq -n --arg body "$(cat)" '{{args: $ARGS.positional, body: $body}}' --args -- "$@" >"$root/call-$count.json"
echo "{{\\"id\\": \\"new$count\\"}}"
"""


class ScoutingVideos(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "bin").mkdir()
        fake = self.root / "bin/hermes"
        fake.write_text(FAKE.format(root=self.root))
        fake.chmod(0o755)
        (self.root / "count").write_text("0")
        (self.root / "limit").write_text("99")
        self.cards = self.root / "cards"
        self.cards.mkdir()
        for i in range(1, 5):
            (self.cards / f"{i}.md").write_text(f"# step {i} of hermes-@N@\nMake hermes-@N@.\n--not a flag\n")
        self.reviews = self.root / "reviews.md"
        self.reviews.write_text("- hermes-2: fine\n")

    def board(self, *cards):
        (self.root / "board.json").write_text(
            json.dumps(
                [{"id": i, "title": t, "status": s} for i, t, s in cards]
                + [{"id": "x", "title": "Something else", "status": "running"}]
            )
        )

    def video(self, n, status="archived", count=4):
        return [(f"v{n}c{i}", f"Scouting video {n}, card {i} of 4: x", status) for i in range(1, count + 1)]

    def run_script(self):
        return subprocess.run(
            ["bash", str(SCRIPT)],
            text=True,
            capture_output=True,
            env={
                "PATH": f"{self.root}/bin:{os.environ['PATH']}",
                "CARDS_DIR": str(self.cards),
                "REVIEWS_FILE": str(self.reviews),
                "WRITER_MODEL": "writer",
                "CHECKER_MODEL": "checker",
                "PROVIDER": "local",
                "ASSIGNEE": "lab",
                "MAX_RUNTIME": "21600",
            },
        )

    def calls(self):
        found = sorted(self.root.glob("call-*.json"))
        return [json.loads(p.read_text()) for p in found]

    def option(self, call, name):
        args = call["args"]
        return args[args.index(name) + 1] if name in args else None

    def assert_skips(self, reason):
        done = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(reason, done.stdout)
        self.assertEqual(self.calls(), [])

    def test_next_video_is_a_chain(self):
        self.board(*self.video(2))
        done = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        calls = self.calls()
        self.assertEqual([c["args"][-1] for c in calls], [f"Scouting video 3, card {i} of 4: step {i} of hermes-3" for i in range(1, 5)])
        self.assertEqual([self.option(c, "--parent") for c in calls], [None, "new1", "new2", "new3"])
        self.assertEqual([self.option(c, "--model") for c in calls], ["writer"] * 3 + ["checker"])
        self.assertEqual(calls[0]["body"], "Make hermes-3.\n--not a flag")

    def test_empty_board_starts_at_one(self):
        self.board()
        self.run_script()
        self.assertTrue(self.calls()[0]["args"][-1].startswith("Scouting video 1, card 1"))

    def test_waits_for_unfinished_video(self):
        self.board(*self.video(2)[:3], ("v2c4", "Scouting video 2, card 4 of 4: x", "blocked"))
        self.assert_skips("v2c4 (blocked)")

    def test_waits_for_review(self):
        self.reviews.write_text("- hermes-1: fine\n- hermes-2:\n- hermes-20: fine\n")
        self.board(*self.video(2))
        self.assert_skips("no review")

    def test_review_may_be_indented_a_little(self):
        self.reviews.write_text(" - hermes-2: good job!\n")
        self.board(*self.video(2))
        self.run_script()
        self.assertEqual(len(self.calls()), 4)

    def test_example_block_is_not_a_review(self):
        self.reviews.write_text("    - hermes-2: an example\n")
        self.board(*self.video(2))
        self.assert_skips("no review")

    def test_missing_reviews_file_waits(self):
        self.reviews.unlink()
        self.board(*self.video(2))
        self.assert_skips("no review")

    def test_missing_card_text(self):
        (self.cards / "3.md").unlink()
        self.board(*self.video(2))
        self.assert_skips("3.md is missing")

    def test_completes_a_partial_set(self):
        self.board(*self.video(2), *self.video(3, "ready", count=2))
        done = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.option(calls[0], "--parent"), "v3c2")
        self.assertIn("video 3, card 3", calls[0]["args"][-1])

    def test_failed_create_fails_the_unit(self):
        self.board(*self.video(2))
        (self.root / "limit").write_text("1")
        self.assertNotEqual(self.run_script().returncode, 0)
        self.assertEqual(len(self.calls()), 1)


if __name__ == "__main__":
    unittest.main()
