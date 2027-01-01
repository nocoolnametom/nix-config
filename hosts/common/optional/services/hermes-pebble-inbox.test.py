"""Tests for hermes-pebble-inbox.sh (the check) and hermes-pebble-inbox-declare.sh.

Run: nix shell nixpkgs#python3 nixpkgs#bash nixpkgs#jq nixpkgs#coreutils nixpkgs#gnugrep nixpkgs#gnused -c python3 -I hosts/common/optional/services/hermes-pebble-inbox.test.py

Offline, in a temporary directory, with a fake `hermes` first on PATH that
shows a board from a file and records the `cron` commands it is given.
"""

import datetime
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).parent
QUIET = '{"wakeAgent": false}'

FAKE = """#!/usr/bin/env bash
set -eu
root={root}
case "$1 $2" in
"kanban list") cat "$root/board.json" ;;
"kanban show") cat "$root/show-$3.json" ;;
"cron create" | "cron edit") jq -nc '$ARGS.positional' --args -- "$@" >>"$root/cron-calls" ;;
*) exit 2 ;;
esac
"""


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for d in ("bin", "home/cron"):
            (self.root / d).mkdir(parents=True)
        fake = self.root / "bin/hermes"
        fake.write_text(FAKE.format(root=self.root))
        fake.chmod(0o755)
        systemctl = self.root / "bin/systemctl"
        systemctl.write_text(f"#!/usr/bin/env bash\ncat {self.root}/trial\n[ \"$(cat {self.root}/trial)\" = active ]\n")
        systemctl.chmod(0o755)
        self.trial("inactive")
        self.jobs()

    def trial(self, state):
        (self.root / "trial").write_text(state)

    def jobs(self, *jobs):
        (self.root / "home/cron/jobs.json").write_text(json.dumps({"jobs": list(jobs)}))

    def run_script(self, name, **env):
        return subprocess.run(
            ["bash", str(HERE / name)],
            text=True,
            capture_output=True,
            env={
                "PATH": f"{self.root}/bin:{os.environ['PATH']}",
                "HERMES_HOME": str(self.root / "home"),
                "STATE_DIR": str(self.root / "state"),
                "JOB_NAME": "Videos",
                **env,
            },
        )


class Check(Base):
    def setUp(self):
        super().setUp()
        self.cards = {}
        self.card("old", "Scouting video 2, card 4 of 4: check it and report", "archived", summary="old video")
        self.card("c3", "Pilot hermes-3, card 3 of 4: build the video", "running")
        self.card("c4", "Pilot hermes-3, card 4 of 4: check and report", "todo")
        self.card("x", "Something else, card 4 of 4: unrelated", "running")

    def card(self, id, title, status, summary=None, reason=None):
        done = 100 if summary else None
        task = {"id": id, "title": title, "status": status, "completed_at": done}
        self.cards[id] = task
        events = [{"kind": "blocked", "payload": {"reason": reason}}] if reason else []
        (self.root / f"show-{id}.json").write_text(json.dumps({"task": task, "latest_summary": summary, "events": events}))
        (self.root / "board.json").write_text(json.dumps(list(self.cards.values())))

    def check(self):
        done = self.run_script("hermes-pebble-inbox.sh", OUTBOX="/outbox", COVERED=str(self.root / "covered"), BUSY_UNIT="trial.service")
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def finish(self, status="done"):
        self.card("c4", "Pilot hermes-3, card 4 of 4: check and report", status, summary="5:01, three titles")

    def test_first_run_is_quiet_about_old_videos(self):
        self.assertEqual(self.check(), QUIET)
        self.assertEqual(self.check(), QUIET)

    def test_finished_video_is_announced_once(self):
        self.check()
        self.finish()
        out = self.check()
        for part in ("FINISHED VIDEO: hermes-3", "/outbox/hermes-3/", "5:01, three titles"):
            self.assertIn(part, out)
        self.assertNotIn("old video", out)
        self.assertEqual(self.check(), QUIET)
        self.finish("archived")
        self.assertEqual(self.check(), QUIET)

    def test_titles_come_from_the_record(self):
        rows = [("Tea Timer", "hermes-3"), ("Old One", "hermes-2"), ("Moon Dial", "hermes-3")]
        (self.root / "covered").write_text("".join(json.dumps({"title": t, "where": w}) + "\n" for t, w in rows))
        self.check()
        self.finish()
        self.assertIn("Titles: Tea Timer; Moon Dial\n", self.check())

    def test_titles_missing_from_the_record(self):
        self.check()
        self.finish()
        self.assertIn("Titles: not recorded yet\n", self.check())

    def test_archived_between_checks_is_still_announced(self):
        self.check()
        self.finish("archived")
        self.assertIn("hermes-3", self.check())

    def test_cancelled_video_is_not_finished(self):
        self.check()
        self.card("c4", "Pilot hermes-3, card 4 of 4: check and report", "archived")
        self.assertEqual(self.check(), QUIET)

    def test_other_cards_and_states_are_quiet(self):
        self.check()
        self.card("c3", "Pilot hermes-3, card 3 of 4: build the video", "done", summary="built")
        self.card("c4", "Pilot hermes-3, card 4 of 4: check and report", "running")
        self.card("x", "Something else, card 4 of 4: unrelated", "blocked", reason="no")
        self.assertEqual(self.check(), QUIET)

    def test_blocked_card_each_time_it_blocks(self):
        self.check()
        title = "Pilot hermes-3, card 3 of 4: build the video"
        for _ in range(2):
            self.card("c3", title, "blocked", reason="disk is full")
            out = self.check()
            self.assertIn("BLOCKED CARD of hermes-3", out)
            self.assertIn("disk is full", out)
            self.assertEqual(self.check(), QUIET)
            self.card("c3", title, "running")
            self.assertEqual(self.check(), QUIET)

    def test_blocked_on_the_first_run(self):
        self.card("s", "Start pebble-scout weekly run", "blocked", reason="which one?")
        self.assertIn("which one?", self.check())

    def ran(self, status, minutes=1):
        when = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=minutes)
        self.jobs({"name": "Videos", "last_status": status, "last_run_at": when.isoformat()})

    def test_news_waits_for_a_model_trial(self):
        self.check()
        self.finish()
        for state in ("activating", "active", "deactivating"):
            self.trial(state)
            self.assertEqual(self.check(), QUIET)
        self.trial("inactive")
        self.assertIn("hermes-3", self.check())

    def test_failed_run_waits_for_a_model_trial(self):
        self.check()
        self.finish()
        first = self.check()
        self.ran("error")
        self.trial("active")
        for _ in range(6):
            self.assertEqual(self.check(), QUIET)
            self.ran("ok")  # how Hermes books a quiet check
        self.trial("inactive")
        self.assertEqual(self.check(), first)
        self.ran("ok")
        self.assertEqual(self.check(), QUIET)

    def test_cut_off_run_is_repeated(self):
        self.check()
        self.finish()
        first = self.check()
        self.ran("ok", minutes=-10)  # the run before this announcement
        self.assertEqual(self.check(), first)
        self.ran("ok")
        self.assertEqual(self.check(), QUIET)

    def test_failed_run_is_repeated_then_given_up(self):
        self.check()
        self.finish()
        first = self.check()
        self.ran("error")
        for _ in range(3):
            self.assertEqual(self.check(), first)
        self.assertEqual(self.check(), QUIET)

    def test_successful_repeat_ends_it(self):
        self.check()
        self.finish()
        first = self.check()
        self.ran("error")
        self.assertEqual(self.check(), first)
        self.ran("ok")
        self.assertEqual(self.check(), QUIET)

    def test_unreadable_board_is_reported_once_and_forgets_nothing(self):
        self.check()
        board = (self.root / "board.json").read_text()
        (self.root / "board.json").write_text("Traceback")
        outs = [self.check() for _ in range(6)]
        self.assertEqual([o == QUIET for o in outs], [True, True, True, False, True, True])
        self.assertIn("PROBLEM", outs[3])
        (self.root / "board.json").write_text(board)
        self.assertEqual(self.check(), QUIET)
        self.finish()
        self.assertIn("hermes-3", self.check())

    def test_unreadable_card_is_tried_again(self):
        self.check()
        self.finish()
        show = self.root / "show-c4.json"
        text = show.read_text()
        show.unlink()
        self.assertEqual(self.check(), QUIET)
        show.write_text(text)
        self.assertIn("hermes-3", self.check())


class Declare(Base):
    def declare(self, prompt):
        (self.root / "prompt").write_text(prompt + "\n")
        done = self.run_script(
            "hermes-pebble-inbox-declare.sh",
            SCHEDULE="every 15m",
            SCRIPT="check.sh",
            PROMPT_FILE=str(self.root / "prompt"),
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        calls = self.root / "cron-calls"
        found = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
        calls.unlink(missing_ok=True)
        return found

    def job(self, prompt):
        self.jobs({"id": "j1", "name": "Videos", "prompt": prompt}, {"id": "j2", "name": "Other", "prompt": "x"})

    def test_creates_then_leaves_alone(self):
        (call,) = self.declare("one")
        self.assertEqual(call[:4], ["cron", "create", "every 15m", "one"])
        self.assertEqual(call[call.index("--deliver") + 1], "inbox")
        self.job("one")
        self.assertEqual(self.declare("one"), [])

    def test_creates_before_hermes_has_any_routine(self):
        (self.root / "home/cron/jobs.json").unlink()
        self.assertEqual(len(self.declare("one")), 1)

    def test_nix_change_lands(self):
        self.declare("one")
        self.job("one")
        self.assertEqual(self.declare("two"), [["cron", "edit", "j1", "--prompt", "two"]])

    def test_change_in_the_app_wins(self):
        self.declare("one")
        self.job("mine")
        self.assertEqual(self.declare("two"), [])
        self.assertEqual(self.declare("three"), [])

    def test_deleted_in_the_app_stays_deleted(self):
        self.declare("one")
        systemctl = self.root / "bin/systemctl"
        systemctl.write_text(f"#!/usr/bin/env bash\ncat {self.root}/trial\n[ \"$(cat {self.root}/trial)\" = active ]\n")
        systemctl.chmod(0o755)
        self.trial("inactive")
        self.jobs()
        self.assertEqual(self.declare("one"), [])


if __name__ == "__main__":
    unittest.main()
