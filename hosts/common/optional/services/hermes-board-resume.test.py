"""Tests for hermes-board-resume.sh: a person's answer on a blocked card unblocks it.

Run from the repo root (offline; a fake `hermes` replays a fixture board):
  nix shell nixpkgs#python3 nixpkgs#jq nixpkgs#bash -c python3 hosts/common/optional/services/hermes-board-resume.test.py
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("hermes-board-resume.sh")

FAKE_HERMES = r"""#!/usr/bin/env python3
import json, os, sys
board = json.load(open(os.environ["FAKE_BOARD"]))
args = sys.argv[1:]
if args[:2] == ["kanban", "list"]:
    print(json.dumps([{"id": c["id"], "status": c["status"]} for c in board]))
elif args[:2] == ["kanban", "show"]:
    card = next(c for c in board if c["id"] == args[2])
    print(json.dumps({"task": {"id": card["id"], "status": card["status"]}, "events": card["events"]}))
elif args[:2] == ["kanban", "unblock"]:
    if args[2] in os.environ.get("FAKE_UNBLOCK_FAILS", "").split(","):
        sys.exit(1)
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write(args[2] + "\n")
else:
    sys.exit(2)
"""


def blocked(at):
    return {"kind": "blocked", "created_at": at, "payload": {"kind": "needs_input"}}


def comment(author, at):
    return {"kind": "commented", "created_at": at, "payload": {"author": author}}


class Resume(unittest.TestCase):
    def run_resume(self, board, authors, fails=""):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            fake = td / "hermes"
            fake.write_text(FAKE_HERMES)
            fake.chmod(0o755)
            (td / "board.json").write_text(json.dumps(board))
            env = dict(
                os.environ,
                PATH=f"{td}:{os.environ['PATH']}",
                FAKE_BOARD=str(td / "board.json"),
                FAKE_LOG=str(td / "log"),
                FAKE_UNBLOCK_FAILS=fails,
            )
            proc = subprocess.run(
                ["bash", str(SCRIPT), *authors], env=env, capture_output=True, text=True
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            log = td / "log"
            return log.read_text().split() if log.exists() else []

    def test_person_answer_unblocks(self):
        board = [{"id": "t_a", "status": "blocked",
                  "events": [comment("worker", 1), blocked(2), comment("tom", 3)]}]
        self.assertEqual(self.run_resume(board, ["tom", "claude"]), ["t_a"])

    def test_later_hermes_comment_keeps_blocked(self):
        # The main profile replaced the card with a follow-up chain after Tom's comment.
        board = [{"id": "t_b", "status": "blocked",
                  "events": [blocked(1), comment("tom", 2), comment("default", 3)]}]
        self.assertEqual(self.run_resume(board, ["tom", "claude"]), [])

    def test_comment_before_block_does_not_count(self):
        board = [{"id": "t_c", "status": "blocked",
                  "events": [comment("tom", 1), blocked(2)]}]
        self.assertEqual(self.run_resume(board, ["tom"]), [])

    def test_reblocked_after_answer_waits_again(self):
        board = [{"id": "t_d", "status": "blocked",
                  "events": [blocked(1), comment("tom", 2), blocked(3), comment("worker", 4)]}]
        self.assertEqual(self.run_resume(board, ["tom"]), [])

    def test_only_blocked_cards_and_listed_authors(self):
        board = [
            {"id": "t_e", "status": "running", "events": [blocked(1), comment("tom", 2)]},
            {"id": "t_f", "status": "blocked", "events": [blocked(1), comment("worker", 2)]},
            {"id": "t_g", "status": "blocked", "events": [blocked(1), comment("claude", 2)]},
        ]
        self.assertEqual(self.run_resume(board, ["tom", "claude"]), ["t_g"])

    def test_no_authors_is_a_no_op(self):
        board = [{"id": "t_h", "status": "blocked", "events": [blocked(1), comment("tom", 2)]}]
        self.assertEqual(self.run_resume(board, []), [])

    def test_one_failed_unblock_does_not_stop_the_rest(self):
        board = [
            {"id": "t_i", "status": "blocked", "events": [blocked(1), comment("tom", 2)]},
            {"id": "t_j", "status": "blocked", "events": [blocked(1), comment("tom", 2)]},
        ]
        self.assertEqual(self.run_resume(board, ["tom"], fails="t_i"), ["t_j"])

    def test_events_out_of_order(self):
        board = [{"id": "t_k", "status": "blocked",
                  "events": [comment("tom", 3), blocked(2), comment("worker", 1)]}]
        self.assertEqual(self.run_resume(board, ["tom"]), ["t_k"])


if __name__ == "__main__":
    sys.exit(0 if unittest.main(exit=False).result.wasSuccessful() else 1)
