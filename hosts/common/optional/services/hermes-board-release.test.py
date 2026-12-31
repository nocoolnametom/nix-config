"""Tests for hermes-board-release.sh: a card wrongly held over a pull request link is released.

Run from the repo root (offline; a fake `hermes` replays a fixture board):
  nix shell nixpkgs#python3 nixpkgs#jq nixpkgs#bash -c python3 hosts/common/optional/services/hermes-board-release.test.py
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("hermes-board-release.sh")
LINK = "PR is open: https://github.com/example/tea-shop/pull/7 please review"

FAKE_HERMES = r"""#!/usr/bin/env python3
import json, os, sys
board = json.load(open(os.environ["FAKE_BOARD"]))
log = os.environ["FAKE_LOG"]
args = sys.argv[1:]
if args[:2] == ["kanban", "list"]:
    print(json.dumps([{"id": c["task"]["id"], "status": c["task"]["status"]} for c in board]))
elif args[:2] == ["kanban", "show"]:
    print(json.dumps(next(c for c in board if c["task"]["id"] == args[2])))
elif args[:2] == ["kanban", "assign"]:
    call = " ".join(args[2:])
    seen = open(log).read().splitlines() if os.path.exists(log) else []
    with open(log, "a") as f:
        f.write(call + "\n")
    if seen.count(call) < json.loads(os.environ["FAKE_FAILS"]).get(call, 0):
        sys.exit(1)
else:
    sys.exit(2)
"""


def event(kind, at, **payload):
    return {"kind": kind, "created_at": at, "payload": payload or None}


def held(at, reason="active_pr"):
    return event("respawn_guarded", at, reason=reason)


def card(id, events, comments=((LINK, 10),), runs=0, status="ready", assignee="lab"):
    return {
        "task": {"id": id, "status": status, "assignee": assignee},
        "events": events,
        "comments": [{"body": body, "created_at": at} for body, at in comments],
        "runs": [{"id": n} for n in range(runs)],
    }


class Release(unittest.TestCase):
    def run_release(self, *board, fails=None, code=0):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            for name, text in (("hermes", FAKE_HERMES), ("sleep", "#!/usr/bin/env bash\n")):
                (td / name).write_text(text)
                (td / name).chmod(0o755)
            (td / "board.json").write_text(json.dumps(board))
            env = dict(
                os.environ,
                PATH=f"{td}:{os.environ['PATH']}",
                FAKE_BOARD=str(td / "board.json"),
                FAKE_LOG=str(td / "log"),
                FAKE_FAILS=json.dumps(fails or {}),
            )
            proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, code, proc.stderr)
            self.stderr = proc.stderr
            log = td / "log"
            return log.read_text().splitlines() if log.exists() else []

    def test_never_run_is_released(self):
        self.assertEqual(self.run_release(card("t_a", [held(20)])), ["t_a none", "t_a lab"])

    def test_unblocked_after_link_is_released(self):
        board = card("t_b", [event("unblocked", 15), held(20)], runs=1)
        self.assertEqual(self.run_release(board), ["t_b none", "t_b lab"])

    def test_unblocked_in_the_same_second_as_the_link(self):
        board = card("t_c", [event("unblocked", 10), held(20)], runs=1)
        self.assertEqual(self.run_release(board), ["t_c none", "t_c lab"])

    def test_card_that_may_have_opened_it_stays_held(self):
        self.assertEqual(self.run_release(card("t_d", [held(20)], runs=1)), [])

    def test_unblocked_before_the_newest_link_stays_held(self):
        board = card("t_e", [event("unblocked", 15), held(20)], ((LINK, 10), (LINK, 18)), runs=1)
        self.assertEqual(self.run_release(board), [])

    def test_already_released_is_left_alone(self):
        board = card("t_f", [held(20), event("assigned", 21, assignee="lab")])
        self.assertEqual(self.run_release(board), [])

    def test_only_this_hold_on_ready_assigned_cards(self):
        self.assertEqual(self.run_release(
            card("t_g", [held(20, "blocker_auth")]),
            card("t_h", [held(20)], status="blocked"),
            card("t_i", [held(20)], assignee=None),
            card("t_j", []),
            card("t_k", [held(20)], (("no link here", 10),)),
        ), [])

    def test_giving_back_is_retried(self):
        calls = self.run_release(card("t_l", [held(20)]), fails={"t_l lab": 2})
        self.assertEqual(calls, ["t_l none"] + ["t_l lab"] * 3)

    def test_left_unassigned_is_an_error(self):
        self.run_release(card("t_m", [held(20)]), fails={"t_m lab": 9}, code=1)
        self.assertIn("UNASSIGNED", self.stderr)

    def test_one_failed_release_does_not_stop_the_rest(self):
        calls = self.run_release(
            card("t_n", [held(20)]), card("t_o", [held(20)]), fails={"t_n none": 9})
        self.assertEqual(calls, ["t_n none", "t_o none", "t_o lab"])


if __name__ == "__main__":
    sys.exit(0 if unittest.main(exit=False).result.wasSuccessful() else 1)
