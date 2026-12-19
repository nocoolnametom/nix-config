"""Tests for hermes-board-follow-up.sh: a required-changes review gets a
follow-up chain (fresh implement -> review -> test/PR) without duplicate
creations, and needs-tom reviews are never touched.

Run from the repo root (offline; a fake `hermes` replays a fixture board):

  nix shell nixpkgs#python3 nixpkgs#jq nixpkgs#bash -c python3 hosts/common/optional/services/hermes-board-follow-up.test.py
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("hermes-board-follow-up.sh")

FAKE_HERMES = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

board = json.load(open(os.environ["FAKE_BOARD"]))
state = Path(os.environ["FAKE_STATE"])
args = sys.argv[1:]

# state files: log.txt (comments: "<card> <body>"), creates.txt (one create:
# "<id> <title> <assignee> <project> <parent> <idempotency-key> <body>")
def log(line):
    with open(state / "log.txt", "a") as f:
        f.write(line + "\n")

def show(card):
    return {"task": {"id": card["id"], "status": card["status"],
                     "title": card.get("title", card["id"]),
                     "assignee": card.get("assignee", "worker"),
                     "project": card.get("project"),
                     "parents": card.get("parents", []),
                     "children": card.get("children", [])},
            "events": card["events"]}

if args[:2] == ["kanban", "list"]:
    print(json.dumps([{"id": c["id"], "status": c["status"]} for c in board]))
elif args[:2] == ["kanban", "show"]:
    card = next(c for c in board if c["id"] == args[2])
    print(json.dumps(show(card)))
elif args[:2] == ["kanban", "comment"]:
    log(f"comment {args[2]} {args[3]}")
elif args[:2] == ["kanban", "create"]:
    title = args[2]
    assignee = "worker"
    idem = ""
    parent = ""
    project = ""
    body_args = []
    i = 3
    while i < len(args):
        if args[i] == "--assignee":
            assignee = args[i + 1]; i += 2
        elif args[i] == "--project":
            project = args[i + 1]; i += 2
        elif args[i] == "--parent":
            parent = args[i + 1]; i += 2
        elif args[i] == "--idempotency-key":
            idem = args[i + 1]; i += 2
        elif args[i] == "--created-by":
            i += 2
        elif args[i] == "--body-file":
            body_args.append("<body-file>"); i += 2
        elif args[i] == "--json":
            i += 1
        else:
            i += 1
    key = idem
    for c in board:
        if c.get("idem") == key:
            print(json.dumps({"id": c["id"]})); sys.exit(0)
    # next id from a counter file
    counter = state / "next_id"
    n = int(counter.read_text()) if counter.exists() else 1
    counter.write_text(str(n + 1))
    new_id = f"t_new{n}"
    log(f"create {new_id}|{title}|{assignee}|{project}|{parent}|{key}")
    print(json.dumps({"id": new_id}))
else:
    sys.exit(2)
"""

TODAY_NOW = int(time.time())
# "now" is read at script runtime; tests use real now for the grace period.


def review_card(id, created_at, reason="", author="worker", verdict=None, children=()):
    events = [{"kind": "blocked", "created_at": created_at,
               "payload": {"reason": reason}}]
    if verdict is not None:
        events.append({"kind": "commented", "created_at": created_at + 1,
                      "payload": {"author": author,
                                 "body": f"Review findings.\nVERDICT: {verdict}"}})
    return {"id": id, "status": "blocked", "title": f"Review: {id}",
            "assignee": "worker", "project": "p_test",
            "parents": ["t_impl"], "children": list(children), "events": events}


class FollowUp(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp())
        self.fake = self.td / "hermes"
        self.fake.write_text(FAKE_HERMES)
        self.fake.chmod(0o755)
        (self.td / "state").mkdir()
        self.env = dict(
            os.environ,
            PATH=f"{self.td}:{os.environ['PATH']}",
            FAKE_BOARD=str(self.td / "board.json"),
            FAKE_STATE=str(self.td / "state"),
        )

    def tearDown(self):
        import shutil
        shutil.rmtree(self.td, ignore_errors=True)

    def run_script(self, board, args=None):
        board = board + [{"id": "t_impl", "status": "done", "title": "Implement: test",
                        "assignee": "worker", "project": "p_test",
                        "parents": [], "children": [], "events": []}]
        (self.td / "board.json").write_text(json.dumps(board))
        proc = subprocess.run(
            ["bash", str(SCRIPT), "--grace-minutes", "10", "tom", "claude"]
            + (args or []),
            env=self.env, capture_output=True, text=True
        )
        return proc

    def log_lines(self):
        log = self.td / "state" / "log.txt"
        return log.read_text().splitlines() if log.exists() else []

    def creates(self):
        return [l for l in self.log_lines() if l.startswith("create ")]

    def comments_on(self, card_id):
        return [l for l in self.log_lines()
                if l.startswith(f"comment {card_id} ")]

    # ---- (a) required-changes + done parent -> chain created ----
    def test_required_changes_done_parent_creates_chain(self):
        board = [{"id": "t_rev", "status": "blocked", "title": "Review: things",
                  "assignee": "worker", "project": "p_test",
                  "parents": ["t_impl"], "children": ["t_test"], "events": [
                      {"kind": "blocked", "created_at": TODAY_NOW - 3600,
                       "payload": {"reason": "required changes"}},
                      {"kind": "commented", "created_at": TODAY_NOW - 3500,
                       "payload": {"author": "worker",
                                   "body": "Findings.\nVERDICT: required-changes"}},
                  ]},
                {"id": "t_test", "status": "todo", "title": "Test and PR: test",
                 "assignee": "worker", "project": "p_test",
                 "parents": ["t_rev"], "children": [], "events": []}]
        proc = self.run_script(board)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        creates = self.creates()
        self.assertEqual(len(creates), 3, proc.stdout + proc.stderr)
        parsed = [c.split("|", 5) for c in creates]
        # creates lines: "create <id>|<title>|<assignee>|<project>|<parent>|<key>"
        parsed = [line.split(" ", 1)[1] for line in creates]
        titles = [p.split("|", 2)[1] for p in parsed]
        self.assertEqual(len(titles), 3)
        self.assertTrue(titles[0].startswith("Follow-up:"), creates)
        self.assertTrue(titles[1].startswith("Review:"), creates)
        self.assertTrue(titles[2].startswith("Test and PR:"), creates)
        impl_id = parsed[0].split("|", 2)[0]
        rev_id = parsed[1].split("|", 2)[0]
        pr_id = parsed[2].split("|", 2)[0]
        self.assertEqual(parsed[1].split("|", 5)[4], impl_id, creates)
        self.assertEqual(parsed[2].split("|", 5)[4], rev_id, creates)
        # comments on old review + old test/PR child
        old_comment = self.comments_on("t_rev")
        self.assertEqual(len(old_comment), 1)
        self.assertIn("Follow-up chain created", old_comment[0])
        self.assertIn("Superseded old test/PR", old_comment[0])
        self.assertIn("do not run it", old_comment[0])
        self.assertEqual(len(self.comments_on("t_test")), 1)
        self.assertIn("do not run this card", self.comments_on("t_test")[0])

    # ---- (b) needs-tom -> no chain ----
    def test_needs_tom_no_chain(self):
        board = [{"id": "t_rev", "status": "blocked", "title": "Review: things",
                  "assignee": "worker", "project": "p_test",
                  "parents": ["t_impl"], "children": [], "events": [
                      {"kind": "blocked", "created_at": TODAY_NOW - 3600,
                       "payload": {"reason": "Tom decides"}},
                      {"kind": "commented", "created_at": TODAY_NOW - 3500,
                       "payload": {"author": "worker",
                                   "body": "Needs Tom.\nVERDICT: needs-tom"}},
                  ]}]
        proc = self.run_script(board)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.creates(), [])

    def test_fallback_keyword_required_changes(self):
        board = [{"id": "t_rev", "status": "blocked", "title": "Review: things",
                  "assignee": "worker", "project": "p_test",
                  "parents": ["t_impl"], "children": [], "events": [
                      {"kind": "blocked", "created_at": TODAY_NOW - 3600,
                       "payload": {"reason": "required changes: fix the export"}}]}]
        proc = self.run_script(board)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.creates()), 3, self.creates())

    def test_fallback_keyword_not_ready(self):
        board = [{"id": "t_rev", "status": "blocked", "title": "Review: things",
                  "assignee": "worker", "project": "p_test",
                  "parents": ["t_impl"], "children": [], "events": [
                      {"kind": "blocked", "created_at": TODAY_NOW - 3600,
                       "payload": {"reason": "not ready for Test/PR"}}]}]
        proc = self.run_script(board)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.creates()), 3, self.creates())

    def test_fallback_question_is_needs_tom(self):
        board = [{"id": "t_rev", "status": "blocked", "title": "Review: things",
                  "assignee": "worker", "project": "p_test",
                  "parents": ["t_impl"], "children": [], "events": [
                      {"kind": "blocked", "created_at": TODAY_NOW - 3600,
                       "payload": {"reason": "Tom, what do you want here?"}}]}]
        proc = self.run_script(board)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.creates(), [])

    # ---- (c) existing follow-up -> no duplicates ----
    def test_existing_chain_comment_no_duplicates(self):
        board = [{"id": "t_rev", "status": "blocked", "title": "Review: things",
                  "assignee": "worker", "project": "p_test",
                  "parents": ["t_impl"], "children": [], "events": [
                      {"kind": "blocked", "created_at": TODAY_NOW - 3600,
                       "payload": {"reason": "required changes"}},
                      {"kind": "commented", "created_at": TODAY_NOW - 3500,
                       "payload": {"author": "default",
                                   "body": "Follow-up chain created: t_aaa -> t_bbb -> t_ccc. Do not run it."}},
                  ]}]
        proc = self.run_script(board)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.creates(), [])
        self.assertEqual(self.comments_on("t_rev"), [])

    # ---- (d) claimed old test/PR -> no duplicate, page Tom ----
    def test_claimed_old_test_pr_no_chain_and_pages_tom(self):
        board = [{"id": "t_rev", "status": "blocked", "title": "Review: things",
                  "assignee": "worker", "project": "p_test",
                  "parents": ["t_impl"], "children": ["t_test"], "events": [
                      {"kind": "blocked", "created_at": TODAY_NOW - 3600,
                       "payload": {"reason": "required changes"}},
                  ]},
                {"id": "t_test", "status": "running", "title": "Test and PR: test",
                 "assignee": "worker", "project": "p_test",
                 "parents": ["t_rev"], "children": [], "events": []}]
        proc = self.run_script(board)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.creates(), [])
        old_comment = self.comments_on("t_rev")
        self.assertEqual(len(old_comment), 1, self.log_lines())
        self.assertIn("not creating a chain", old_comment[0])
        self.assertIn("Tom", old_comment[0])

    # ---- human comment since block (resume owns it) -> no chain ----
    def test_human_comment_since_block_no_chain(self):
        board = [{"id": "t_rev", "status": "blocked", "title": "Review: things",
                  "assignee": "worker", "project": "p_test",
                  "parents": ["t_impl"], "children": [], "events": [
                      {"kind": "blocked", "created_at": TODAY_NOW - 3600,
                       "payload": {"reason": "required changes"}},
                      {"kind": "commented", "created_at": TODAY_NOW - 3500,
                       "payload": {"author": "tom", "body": "overridden"}},
                  ]}]
        proc = self.run_script(board)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.creates(), [])

    # ---- fresh block (within grace) -> no chain ----
    def test_grace_period_no_chain(self):
        board = [{"id": "t_rev", "status": "blocked", "title": "Review: things",
                  "assignee": "worker", "project": "p_test",
                  "parents": ["t_impl"], "children": [], "events": [
                      {"kind": "blocked", "created_at": TODAY_NOW - 60,
                       "payload": {"reason": "required changes"}},
                  ]}]
        proc = self.run_script(board)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.creates(), [])

    # ---- parent not done -> no chain ----
    def test_parent_not_done_no_chain(self):
        board = [{"id": "t_rev", "status": "blocked", "title": "Review: things",
                  "assignee": "worker", "project": "p_test",
                  "parents": ["t_impl"], "children": [], "events": [
                      {"kind": "blocked", "created_at": TODAY_NOW - 3600,
                       "payload": {"reason": "required changes"}},
                  ]},
                {"id": "t_impl", "status": "running", "title": "Implement: test",
                 "assignee": "worker", "project": "p_test",
                 "parents": [], "children": [], "events": []}]
        proc = self.run_script(board)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.creates(), [])

    # ---- old test/PR child done -> superseded comment only ----
    def test_old_test_pr_done_still_superseded(self):
        board = [{"id": "t_rev", "status": "blocked", "title": "Review: things",
                  "assignee": "worker", "project": "p_test",
                  "parents": ["t_impl"], "children": ["t_test"], "events": [
                      {"kind": "blocked", "created_at": TODAY_NOW - 3600,
                       "payload": {"reason": "required changes"}},
                  ]},
                {"id": "t_test", "status": "archived", "title": "Test and PR: test",
                 "assignee": "worker", "project": "p_test",
                 "parents": ["t_rev"], "children": [], "events": []}]
        proc = self.run_script(board)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.creates()), 3, proc.stderr)
        comments = self.comments_on("t_rev")
        self.assertEqual(len(comments), 1)
        self.assertIn("Superseded old test/PR: t_test", comments[0])

    # ---- t_47fc924f: the real backfilled review (suppressed by chain) ----
    def test_backfill_review_suppressed_fixture(self):
        # Shape of the real t_47fc924f: blocked, follow-up chain comment already there.
        board = [{"id": "t_47fc924f", "status": "blocked",
                  "title": "Review: heal probe wiring",
                  "assignee": "worker", "project": "p_test",
                  "parents": ["t_impl"], "children": ["t_d2396852"], "events": [
                      {"kind": "blocked", "created_at": TODAY_NOW - 7200,
                       "payload": {"reason": "required changes"}},
                      {"kind": "commented", "created_at": TODAY_NOW - 7000,
                       "payload": {"author": "default",
                                   "body": "Follow-up chain created: t_9f18a8bd -> t_6323bb68 -> t_d2396852. "
                                           "Superseded old test/PR: t_3c5f95fc; do not run it."}},
                  ]}]
        proc = self.run_script(board)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.creates(), [])


if __name__ == "__main__":
    sys.exit(0 if unittest.main(exit=False).result.wasSuccessful() else 1)
