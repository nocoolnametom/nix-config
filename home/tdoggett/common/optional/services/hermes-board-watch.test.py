"""Tests for the board watch: which cards ask for Tom, and what the phone gets.

Run from the repo root (offline; a fake `hermes` and a local ntfy stand-in):
  nix shell nixpkgs#python3 nixpkgs#jq nixpkgs#curl nixpkgs#bash -c python3 home/tdoggett/common/optional/services/hermes-board-watch.test.py
"""

import base64
import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).parent
NOW = 100_000
ASK = (
    "ASK TOM: Which colour should the tea shop's sign be?\n"
    "I NEED: A or B\n"
    "OPTIONS: A) green B) blue. I recommend A.\n"
    "IF NO ANSWER: the sign waits; nothing else does."
)

FAKE_HERMES = r"""#!/usr/bin/env python3
import json, os, sys
board = json.load(open(os.environ["FAKE_BOARD"]))
args = sys.argv[1:]
if os.environ.get("FAKE_FAILS") == args[1]:
    sys.exit(1)
if args[:2] == ["kanban", "list"]:
    print(json.dumps([c["task"] for c in board]))
elif args[:2] == ["kanban", "show"]:
    print(json.dumps(next(c for c in board if c["task"]["id"] == args[2])))
else:
    sys.exit(2)
"""


def card(status="blocked", reason="review failed", age=60, comments=()):
    return {
        "task": {"id": "t_a", "title": "Paint the sign", "status": status, "assignee": "worker"},
        "events": [{"kind": "blocked", "created_at": NOW - age, "payload": {"reason": reason}}],
        "comments": [{"author": a, "created_at": NOW - ago, "body": b} for a, ago, b in comments],
    }


class Events(unittest.TestCase):
    def run_events(self, *board, fails=""):
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td, "hermes")
            fake.write_text(FAKE_HERMES)
            fake.chmod(0o755)
            Path(td, "board.json").write_text(json.dumps(board))
            env = dict(os.environ, PATH=f"{td}:{os.environ['PATH']}", FAKE_FAILS=fails,
                       FAKE_BOARD=f"{td}/board.json", HERMES_BOARD_WATCH_NOW=str(NOW))
            return subprocess.run(["bash", str(HERE / "hermes-board-watch-events.sh")],
                                  env=env, capture_output=True, text=True)

    def lines(self, *board):
        proc = self.run_events(*board)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.splitlines()

    def asked(self, *board):
        (line,) = self.lines(*board)
        self.assertTrue(line.startswith("ask {"), line)
        return json.loads(line[4:])["text"]

    def test_question_in_reason(self):
        self.assertTrue(self.asked(card(reason=ASK)).startswith("Which colour"))

    def test_question_after_a_report_and_in_bold(self):
        self.assertEqual(self.asked(card(reason="Tests pass.\n\n**ASK TOM:** Ship it?")), "Ship it?")

    def test_newest_agent_comment_wins(self):
        c = card(reason=ASK, comments=[("default", 30, "ASK TOM: Newer?")])
        self.assertEqual(self.asked(c), "Newer?")

    def test_ignores_people_and_comments_before_the_block(self):
        self.assertEqual(self.lines(card(comments=[
            ("default", 90, "ASK TOM: Old?"), ("tom", 30, "ASK TOM: Mine?"),
            ("claude", 20, "ASK TOM: Mine?")])), [])

    def test_failure_report_is_not_a_question(self):
        self.assertEqual(self.lines(card(reason="I could not ASK TOM: no chat")), [])
        self.assertEqual(self.lines(card(reason="ASK TOM:  ")), [])

    def test_blocked_two_hours_without_question(self):
        self.assertEqual(self.lines(card(age=7199)), [])
        self.assertEqual(self.lines(card(age=7200)), ['stuck {"id":"t_a","title":"Paint the sign"}'])

    def test_review_and_running(self):
        self.assertEqual(self.lines(card(status="review")), ["review t_a worker Paint the sign"])
        self.assertEqual(self.lines(card(status="running", reason=ASK)), [])

    def test_unreadable_board_is_an_error(self):
        for call in ("list", "show"):
            self.assertEqual(self.run_events(card(), fails=call).returncode, 2)


class PullRequests(unittest.TestCase):
    def test_only_a_ready_pull_request_asks_for_the_owner(self):
        url = "https://example.com/x/pull/"
        records = {
            "new": {"url": url + "1", "card": "t_a"},
            "ready": {"url": url + "2", "card": None, "ready": "abc", "rounds": 1},
            "round": {"url": url + "3", "card": "t_c", "rounds": 2},
            "gate": {"url": url + "4", "card": "t_d", "rounds": 3, "gate": "t_g"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            prs = Path(tmp, "hermes-git-publish/prs")
            (prs / "closed").mkdir(parents=True)
            for name, record in records.items():
                (prs / f"{name}.json").write_text(json.dumps(record))
            (prs / "closed/old.json").write_text(json.dumps({"url": url + "0", "ready": "abc"}))
            proc = subprocess.run(["bash", "-euo", "pipefail", str(HERE / "hermes-board-watch-prs.sh")],
                                  env=dict(os.environ, XDG_STATE_HOME=tmp), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), [
            f"pull request opened, nothing to do yet: {url}1 (card t_a)",
            f"pull request open, waiting for your review: {url}2 (card -)"])


class Notify(unittest.TestCase):
    def notify(self, *lines, token="", reject=""):
        got = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                bad = bool(reject) and reject in body["title"]
                if not bad:
                    got.append((body, self.headers.get("Authorization")))
                self.send_response(500 if bad else 200)
                self.end_headers()

            def log_message(self, *_):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            env = dict(os.environ, NTFY_URL=f"http://127.0.0.1:{server.server_port}",
                       NTFY_TOPIC="test", NTFY_TOKEN=token, no_proxy="*")
            proc = subprocess.run(["bash", str(HERE / "hermes-board-notify.sh")], env=env,
                                  input="\n".join(lines) + "\n", capture_output=True, text=True)
        finally:
            server.shutdown()
            server.server_close()
        return proc, got

    ask = "ask " + json.dumps({"id": "t_a", "title": "Café sign", "text": ASK[9:]})
    stuck = 'stuck {"id":"t_b","title":"Sweep"}'
    pr = "pull request open, waiting for your review: https://example.com/x/pull/7 (card t_c)"

    new_pr = "pull request opened, nothing to do yet: https://example.com/x/pull/8 (card t_c)"

    def test_question(self):
        proc, got = self.notify(self.ask)
        self.assertEqual((proc.returncode, proc.stdout), (0, ""), proc.stderr)
        ((msg, _),) = got
        self.assertEqual(msg["title"], "Hermes needs your answer: Café sign")
        self.assertEqual(msg["priority"], 4)
        self.assertIn("hermes-agent", msg["tags"])
        self.assertEqual(msg["message"], (
            "QUESTION: Which colour should the tea shop's sign be?\n\n"
            "I NEED: A or B\n\n"
            "OPTIONS: A) green B) blue. I recommend A.\n\n"
            "IF NO ANSWER: the sign waits; nothing else does.\n\n"
            "TO ANSWER, post this here in ntfy, or tell Hermes in Kyllene:\nAnswer for t_a: ..."))

    def test_long_question_keeps_how_to_answer(self):
        _, got = self.notify("ask " + json.dumps({"id": "t_a", "title": "T", "text": "é" * 9000}))
        self.assertTrue(got[0][0]["message"].endswith("Answer for t_a: ..."))
        self.assertLess(len(got[0][0]["message"].encode()), 4096)

    def test_each_need_is_its_own_message_and_the_rest_is_quiet(self):
        _, got = self.notify("review t_d - Dust", self.ask, self.pr, self.new_pr, self.stuck)
        self.assertEqual([(m["title"], m["priority"]) for m, _ in got], [
            ("Hermes needs your answer: Café sign", 4),
            ("Hermes needs your review: pull request #7", 4),
            ("Hermes card on hold: Sweep", 3),
            ("Hermes status (no answer needed)", 2)])
        self.assertEqual(got[1][0]["click"], "https://example.com/x/pull/7")
        self.assertEqual(got[3][0]["message"], "review t_d - Dust\n" + self.new_pr)

    def test_gateway_down_is_not_quiet(self):
        _, got = self.notify("gateway hermes-agent is failed")
        self.assertEqual(got[0][0]["priority"], 3)

    def test_unsent_lines_are_returned(self):
        proc, got = self.notify(self.ask, self.pr, "one", "two", reject="answer")
        self.assertEqual((proc.returncode, proc.stdout), (1, self.ask + "\none\ntwo\n"))
        self.assertEqual(len(got), 1)

    def test_auth(self):
        basic = "Basic " + base64.b64encode(b"me:pw").decode()
        for token, header in (("", None), ("me:pw", basic), ("tk_x", "Bearer tk_x")):
            self.assertEqual(self.notify("x", token=token)[1][0][1], header)


if __name__ == "__main__":
    unittest.main()
