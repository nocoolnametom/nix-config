"""Tests for hermes_pr_watch.py: it creates cards, but never starts one.

Starting cards is hermes-board-advance's job, because it is what honours
hermes-board-pause. On 2026-12-28 hermes-pr-watch dispatched a merged pull
request's retro card itself, in the middle of a pause.

It also never opens a round, or a conflict card, for a pull request that is
already merged -- the state is re-checked right before every such card, since
the reads in between can span a merge -- and retires the round cards a merge
orphans: PR #50, #51 and #52 each burned a worker run on a round that could
not reach main (retro t_10242e53).

Run: nix shell nixpkgs#python3 nixpkgs#bash nixpkgs#jq -c python3 pkgs/hermes-pr-watch/hermes_pr_watch.test.py

Offline: `hermes` and `git` are fakes, GitHub is a small server on the
loopback, and the state is in a temporary directory.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

PROGRAM = Path(__file__).resolve().with_name("hermes_pr_watch.py")

FAKE_HERMES = r"""#!/usr/bin/env bash
echo "$*" >>"$CALLS"
case "$1 $2" in
"kanban list") cat "$FIXTURES/board.json" ;;
"kanban show")
	runs=$(jq -c --arg id "$3" '.[$id] // 0' "$FIXTURES/runs.json")
	arr=""
	for ((i = 1; i <= runs; i++)); do arr="${arr:+$arr,}$i"; done
	echo "{\"runs\": [$arr]}"
	;;
"kanban create")
	n=$(cat "$FIXTURES/createn" 2>/dev/null || echo 0)
	n=$((n + 1))
	echo "$n" >"$FIXTURES/createn"
	cat >"$FIXTURES/body_$n"
	echo '{"id": "t_new"}'
	;;
esac
"""



class GitHub(BaseHTTPRequestHandler):
    """Answers from the server's `fixtures`; the pull request's state moves on with each look at it."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        path, _, query = self.path.partition("?")
        fixtures = self.server.fixtures
        if path.endswith("/comments"):
            answer = fixtures["inline" if "/pulls/" in path else "general"]
        elif path.endswith("/reviews"):
            answer = fixtures["reviews"]
        elif "/git/ref/heads/" in path:
            answer = fixtures["ref"]
        else:
            self.server.looks += 1
            answer = fixtures["pr"][min(self.server.looks, len(fixtures["pr"])) - 1]
        if "per_page" in query:
            page = int(query.rpartition("=")[2])
            answer = answer[(page - 1) * 100:page * 100]
        body = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# The only git the conflict branch reaches before a card opens is branch
# checkout's `worktree list` (no worktrees: the path it was given is the
# one to use) and the wait gate's `merge-base --is-ancestor` (the base tip
# is already in origin/main, so the card may open). Anything else failing
# loudly keeps a future git call from passing untested.
FAKE_GIT = r"""#!/usr/bin/env bash
case "$*" in
*"worktree list"*) exit 0 ;;
*"merge-base --is-ancestor"*) exit 0 ;;
*) exit 1 ;;
esac
"""

MERGED = {"state": "closed", "merged": True, "closed_at": "2026-01-01T00:00:00Z"}
OPEN = {"state": "open", "merged": False, "mergeable_state": "clean",
        "head": {"sha": "abc123"}}
DIRTY = {"state": "open", "merged": False, "mergeable_state": "dirty",
         "head": {"sha": "abc123"}, "base": {"ref": "main"}}
REF = {"object": {"sha": "1234567890abcdef1234567890abcdef12345678"}}

REVIEWERS = ["Copilot", "copilot-pull-request-reviewer[bot]", "owner"]
CONFIG = {"reviewers": REVIEWERS, "quiet_seconds": 600, "max_rounds": 2, "max_conflict_rounds": 3, "priority": 1000,
          "close_grace_seconds": 300, "retro": "retro", "model": "example-model", "provider": "example-provider", "max_reviews": 3}


def run_watch(record=None, board=None, runs=None, pr=None, inline=None,
              reviews=None, general=None, ref=None):
    """One pass over one pull request; returns (process, hermes calls, record closed, card bodies).

    The defaults reproduce the case the file was written for: a single merged
    pull request against an empty board. "@REPO@" in a record's repo_path is
    replaced by an existing temporary directory.
    """
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "repo").mkdir()
        fakes = tmp / "bin"
        fakes.mkdir()
        for name, text in {"hermes": FAKE_HERMES, "git": FAKE_GIT,
                           "copilot": '#!/usr/bin/env bash\necho "copilot ${*:2}" >>"$CALLS"\necho asked\n',
                           "token": "#!/usr/bin/env bash\necho fake\n"}.items():
            (fakes / name).write_text(text)
            (fakes / name).chmod(0o755)
        (tmp / "config.json").write_text(json.dumps({
            **CONFIG, "token_command": [str(fakes / "token")], "copilot_command": [str(fakes / "copilot"), "token-file"]}))
        prs = tmp / "state/hermes-git-publish/prs"
        prs.mkdir(parents=True)
        if record is None:
            record = {"repo": "owner/repo", "number": 1, "url": "https://example.invalid/1",
                      "card": "t_old", "pushed": 0}
        record = {k: (str(tmp / "repo") if v == "@REPO@" else v) for k, v in record.items()}
        (prs / "repo__1.json").write_text(json.dumps(record))
        fixtures = tmp / "fixtures"
        fixtures.mkdir()
        for name, value in {"board": board or [], "runs": runs or {}}.items():
            (fixtures / f"{name}.json").write_text(json.dumps(value))
        server = HTTPServer(("127.0.0.1", 0), GitHub)
        server.looks = 0
        server.fixtures = {"pr": [MERGED] if pr is None else pr, "inline": inline or [], "reviews": reviews or [],
                           "general": general or [], "ref": REF if ref is None else ref}
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        calls = tmp / "calls"
        calls.touch()
        run = subprocess.run(
            [sys.executable, "-I", str(PROGRAM), "--config", str(tmp / "config.json")],
            env={
                "PATH": f"{fakes}:{os.environ['PATH']}",
                "HOME": str(tmp),
                "HERMES_GITHUB_API": f"http://127.0.0.1:{server.server_port}",
                "XDG_STATE_HOME": str(tmp / "state"),
                "CALLS": str(calls),
                "FIXTURES": str(fixtures),
            },
            capture_output=True,
            text=True,
        )
        server.shutdown()
        server.server_close()
        kept = [*prs.glob("*.json"), *prs.glob("closed/*.json")]
        run.record = json.loads(kept[0].read_text())
        bodies = {p.name: p.read_text() for p in fixtures.glob("body_*")}
        return run, calls.read_text().splitlines(), (prs / "closed/repo__1.json").exists(), bodies


class PrWatch(unittest.TestCase):
    def test_merged_pr_gets_a_card_that_is_not_started(self):
        run, calls, closed, _ = run_watch()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(closed)
        self.assertEqual(len([c for c in calls if c.startswith("kanban create Retro:")]), 1, calls)
        self.assertEqual([c for c in calls if "dispatch" in c], [])

    def test_merged_pr_retires_round_cards_in_every_open_status(self):
        """PR #50/#51/#52: the merge branch only archived unstarted
        todo/ready/blocked cards, so a running card (PR #50's run 952) and a
        paused one (PR #52's t_4c28b549, scheduled) stayed open against the
        merged pull request. Every open status must be retired, and the retro
        must salvage from the retired cards, not from an empty list."""
        record = {"repo": "owner/repo", "number": 1, "url": "https://example.invalid/1",
                  "card": "t_old", "pushed": 0,
                  "followups": ["t_run", "t_sched", "t_blk", "t_todo", "t_done", "t_arch"]}
        board = [{"id": "t_run", "status": "running"},
                 {"id": "t_sched", "status": "scheduled"},
                 {"id": "t_blk", "status": "blocked"},
                 {"id": "t_todo", "status": "todo"},
                 {"id": "t_done", "status": "done"},
                 {"id": "t_arch", "status": "archived"}]
        run, calls, closed, bodies = run_watch(record=record, board=board,
                                               runs={"t_run": 1, "t_blk": 2})
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(closed)
        archived = [c.split()[2] for c in calls if c.startswith("kanban archive ")]
        self.assertEqual(archived, ["t_run", "t_sched", "t_blk", "t_todo"], calls)
        # A running card is reclaimed first so its worker stops before the
        # archive ends its run (matching the cancelled-without-merge branch).
        reclaim_i = next((i for i, c in enumerate(calls) if c.startswith("kanban reclaim ")), None)
        archive_i = next((i for i, c in enumerate(calls) if c.startswith("kanban archive ")), None)
        self.assertIsNotNone(reclaim_i, calls)
        self.assertLess(reclaim_i, archive_i)
        # The comment on a card that never ran says so; the comment on one
        # that did run points at its result and commits.
        commented = {c.split()[2]: c for c in calls if c.startswith("kanban comment ")}
        self.assertIn("merged before this card ran", commented["t_todo"])
        self.assertIn("merged before this card finished", commented["t_run"])
        # The retro salvages from the retired cards.
        creates = [c for c in calls if c.startswith("kanban create ")]
        self.assertEqual(len(creates), 1, calls)
        self.assertTrue(creates[0].startswith("kanban create Retro:"))
        for tid in ("t_run", "t_sched", "t_blk", "t_todo"):
            self.assertIn(tid, bodies["body_1"])
        self.assertIn("retired", bodies["body_1"])

    def test_round_not_opened_for_pr_merged_mid_run(self):
        """The state read at the top of the loop is minutes old by the time a
        round is about to open; it is re-checked, and a pull request merged
        in that window gets no round at all (the next pass retires and
        retros). The fake serves the pull request endpoint twice: open
        first, closed second."""
        record = {"repo": "owner/repo", "number": 1, "url": "https://example.invalid/1",
                  "card": "t_old", "pushed": 0, "handled": [], "rounds": 0,
                  "repo_path": "@REPO@", "branch": "hermes/x"}
        inline = [{"id": 1, "user": {"login": REVIEWERS[0]}, "path": "a.nix",
                   "body": "Please fix this.", "created_at": "2026-01-01T00:00:00Z",
                   "html_url": "https://example.invalid/1#issuecomment-1"}]
        run, calls, closed, _ = run_watch(record=record, board=[], pr=[OPEN, MERGED],
                                          inline=inline)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertFalse(closed)
        self.assertEqual([c for c in calls if c.startswith("kanban create")], [], calls)
        self.assertIn("closed before a round could open", run.stdout)

    def test_conflict_card_not_opened_for_pr_merged_mid_run(self):
        """The conflict branch reads GitHub again after the state check at
        its top -- the base tip, and the comments when comments_due is
        consulted -- and the human can merge in that window. The fake serves
        the pull request endpoint three times: dirty and open, open for the
        check at the branch's top, closed for the recheck right before the
        card."""
        record = {"repo": "owner/repo", "number": 1, "url": "https://example.invalid/1",
                  "card": "t_old", "pushed": 0, "handled": [], "rounds": 0,
                  "repo_path": "@REPO@", "branch": "hermes/x"}
        run, calls, closed, _ = run_watch(record=record, pr=[DIRTY, OPEN, MERGED])
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertFalse(closed)
        self.assertEqual([c for c in calls if c.startswith("kanban create")], [], calls)
        self.assertIn("closed before a conflict card could open", run.stdout)

    def test_stuck_conflict_card_not_opened_for_pr_merged_mid_run(self):
        """The same recheck guards the "needs Tom" conflict card, which opens
        when the card's clone is gone: the base-tip read before it can span
        a merge too."""
        record = {"repo": "owner/repo", "number": 1, "url": "https://example.invalid/1",
                  "card": "t_old", "pushed": 0, "handled": [], "rounds": 0,
                  "repo_path": "/nonexistent/clone", "branch": "hermes/x"}
        run, calls, closed, _ = run_watch(record=record, pr=[DIRTY, OPEN, MERGED])
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertFalse(closed)
        self.assertEqual([c for c in calls if c.startswith("kanban create")], [], calls)
        self.assertIn("closed before a conflict card could open", run.stdout)


def comment(id, body="Please fix this.", login=None):
    return {"id": id, "user": {"login": login or REVIEWERS[0]}, "path": "a.nix", "body": body,
            "created_at": "2026-01-01T00:00:00Z"}


class Rounds(unittest.TestCase):
    """Two automatic rounds, each followed by a Copilot review; then one card
    Tom moves to Ready for each further round."""

    BASE = {"repo": "owner/repo", "number": 1, "url": "https://example.invalid/1", "card": "t_old",
            "pushed": 0, "handled": [], "rounds": 0, "repo_path": "@REPO@", "branch": "hermes/x"}
    OUT = {**BASE, "rounds": 2, "copilot_round": 2, "followups": ["t_f", "t_r"], "handled": ["rc:1"]}
    GATED = {**OUT, "gate": "t_gate", "gate_keys": ["rc:2"]}

    def watch(self, record, board=(), **kw):
        run, calls, _, bodies = run_watch(record=record, board=list(board), pr=kw.pop("pr", [OPEN]), **kw)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual([c for c in calls if "dispatch" in c], [])
        return run, calls, bodies

    def test_copilot_is_asked_after_an_automatic_round_that_changed_something(self):
        record = {**self.BASE, "rounds": 1, "round_head": "old", "followups": ["t_f", "t_r"]}
        done = [{"id": "t_r", "status": "done"}]
        run, calls, _ = self.watch(record, done)
        self.assertIn("copilot owner/repo 1 3", calls)
        self.assertGreater(run.record["pushed"], 0)  # the review gets a quiet spell
        again, calls, _ = self.watch({**run.record, "repo_path": "@REPO@"}, done)
        self.assertEqual([c for c in calls if c.startswith("copilot")], [])

    def test_copilot_is_not_asked_mid_round_without_a_change_or_after_toms_rounds(self):
        for change, status in (({}, "running"), ({"round_head": "abc123"}, "done"), ({"rounds": 3}, "done")):
            with self.subTest(change=change, status=status):
                record = {**self.BASE, "rounds": 1, "round_head": "old", "followups": ["t_r"], **change}
                _, calls, _ = self.watch(record, [{"id": "t_r", "status": status}])
                self.assertEqual([c for c in calls if c.startswith("copilot")], [])

    def test_third_batch_of_comments_goes_to_one_unassigned_blocked_card(self):
        run, calls, bodies = self.watch(self.OUT, inline=[comment(1), comment(2, "Still wrong.")])
        creates = [c for c in calls if c.startswith("kanban create")]
        self.assertEqual(len(creates), 1, calls)
        self.assertIn("--initial-status blocked", creates[0])
        self.assertNotIn("--assignee", creates[0])
        self.assertIn("Still wrong.", bodies["body_1"])
        self.assertEqual((run.record["gate"], run.record["gate_keys"]), ("t_new", ["rc:2"]))
        self.assertNotIn("rc:2", run.record["handled"])  # the next round still gets it
        self.assertTrue(any("ASK TOM:" in c for c in calls), calls)

    def test_later_comments_are_added_to_the_card_once(self):
        board = [{"id": "t_gate", "status": "blocked"}]
        inline = [comment(1), comment(2), comment(3, "And this too.", REVIEWERS[-1])]
        run, calls, _ = self.watch(self.GATED, board, inline=inline)
        text = "\n".join(calls)
        self.assertIn("kanban comment t_gate", text)
        self.assertIn("And this too.", text)
        self.assertNotIn("Please fix this.", text)
        self.assertNotIn("kanban create", text)
        _, calls, _ = self.watch({**run.record, "repo_path": "@REPO@"}, board, inline=inline)
        self.assertEqual([c for c in calls if "comment" in c or "create" in c], [])

    def test_a_card_tom_put_away_returns_only_for_a_new_comment(self):
        for status in ("archived", "done"):
            with self.subTest(status):
                board = [{"id": "t_gate", "status": status}]
                _, calls, _ = self.watch(self.GATED, board, inline=[comment(1), comment(2)])
                self.assertEqual([c for c in calls if "comment" in c or "create" in c], [])
                run, calls, bodies = self.watch(self.GATED, board,
                                                inline=[comment(1), comment(2), comment(3, "One more thing.")])
                self.assertEqual(len([c for c in calls if c.startswith("kanban create")]), 1, calls)
                self.assertIn("One more thing.", bodies["body_1"])
                self.assertEqual((run.record["gate"], run.record["gate_keys"]), ("t_new", ["rc:2", "rc:3"]))

    def test_ready_starts_one_round_with_every_open_comment(self):
        run, calls, bodies = self.watch(self.GATED, [{"id": "t_gate", "status": "ready"}],
                                        inline=[comment(1), comment(2, "Second."), comment(3, "Third.")])
        creates = [c for c in calls if c.startswith("kanban create")]
        self.assertEqual([c.split(":")[0] for c in creates],
                         ["kanban create Fix review comments", "kanban create Review follow-up"])
        self.assertTrue("Second." in bodies["body_1"] and "Third." in bodies["body_1"])
        self.assertEqual((run.record["rounds"], run.record["gate_round"]), (3, 3))
        self.assertEqual([c for c in calls if c.startswith("kanban block")], [])

    def test_card_waits_during_the_round_and_is_blocked_after_it(self):
        record = {**self.GATED, "rounds": 3, "gate_round": 3, "handled": ["rc:1", "rc:2"], "gate_kind": "needs_input"}
        gate = {"id": "t_gate", "status": "ready"}
        _, calls, _ = self.watch(record, [gate, {"id": "t_r", "status": "running"}])
        self.assertEqual([c for c in calls if not c.startswith("kanban list")], [])
        run, calls, _ = self.watch(record, [gate, {"id": "t_r", "status": "done"}])
        blocks = [c for c in calls if c.startswith("kanban block t_gate ASK TOM:")]
        self.assertEqual(len(blocks), 1, calls)
        # Not the same kind twice in a row: Hermes would send it to triage.
        self.assertEqual(run.record["gate_kind"], "capability")
        self.assertNotIn("gate_round", run.record)
        self.assertEqual([c for c in calls if c.startswith("copilot")], [])

    def test_ready_without_a_new_comment_blocks_again_and_starts_nothing(self):
        record = {**self.GATED, "handled": ["rc:1", "rc:2"]}
        _, calls, _ = self.watch(record, [{"id": "t_gate", "status": "ready"}], inline=[comment(1), comment(2)])
        self.assertTrue(any(c.startswith("kanban block t_gate") for c in calls), calls)
        self.assertEqual([c for c in calls if c.startswith("kanban create")], [])

    def test_merge_closes_the_card_and_starts_the_retro(self):
        for status in ("blocked", "ready"):
            with self.subTest(status):
                run, calls, bodies = self.watch(self.GATED, [{"id": "t_gate", "status": status}], pr=[MERGED],
                                                inline=[comment(2)])
                self.assertIn("kanban archive t_gate", calls)
                self.assertNotIn("retired", run.record)
                self.assertEqual(len([c for c in calls if c.startswith("kanban create Retro:")]), 1)
                self.assertIn("good enough", bodies["body_1"])

    def test_a_long_discussion_is_read_to_its_end(self):
        record = {**self.BASE, "handled": [f"rc:{i}" for i in range(150)]}
        _, _, bodies = self.watch(record, inline=[comment(i) for i in range(150)] + [comment(150, "The newest one.")])
        self.assertIn("The newest one.", bodies["body_1"])


def review(age, state="APPROVED"):
    """Copilot's review, that many seconds ago."""
    return {"id": 9, "user": {"login": REVIEWERS[1]}, "state": state, "body": "### Overview",
            "submitted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age))}


class Ready(unittest.TestCase):
    """`ready` in the record is what sends Tom "needs your review": once, and only when nothing is left to do."""

    def ready(self, reviews=(), board=(), pr=OPEN, inline=(), **change):
        now = int(time.time())
        record = {**Rounds.BASE, "created": now - 3600, "pushed": now - 3600, **change}
        run, calls, _, _ = run_watch(record=record, board=list(board), pr=[pr], reviews=list(reviews), inline=list(inline))
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.record.get("ready")

    def test_ready_after_a_clean_review(self):
        self.assertEqual(self.ready([review(1800)]), "abc123")

    def test_not_ready_before_copilot_answered_unless_it_never_does(self):
        self.assertIsNone(self.ready())
        self.assertIsNone(self.ready([review(3000)], copilot_asked=int(time.time()) - 2000))
        self.assertEqual(self.ready([review(300)], copilot_asked=int(time.time()) - 2000), "abc123")
        self.assertEqual(self.ready(created=0), "abc123")

    def test_not_ready_while_something_is_left_to_do(self):
        now = int(time.time())
        clean = [review(60)]
        for name, change in {"a card runs": {"followups": ["t_r"], "board": [{"id": "t_r", "status": "running"}]},
                             "a comment": {"inline": [comment(1)]}, "just pushed": {"pushed": now - 60},
                             "a draft": {"pr": {**OPEN, "draft": True}},
                             "the gate has it": {"gate": "t_gate", "gate_keys": [], "board": [{"id": "t_gate", "status": "blocked"}]}}.items():
            with self.subTest(name):
                self.assertIsNone(self.ready(clean, **change))

    def test_said_again_only_after_more_work(self):
        now = int(time.time())
        self.assertEqual(self.ready([review(60)], ready="abc123"), "abc123")
        self.assertIsNone(self.ready([review(60)], ready="older", pushed=now - 60))
        self.assertIsNone(self.ready([review(60)], ready="abc123", inline=[comment(1)]))


if __name__ == "__main__":
    unittest.main()
