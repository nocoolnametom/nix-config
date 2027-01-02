"""Tests for hermes-trial-hold.sh: no new cards while another host runs a trial.

Run from the repo root (offline; fake ssh and systemctl, the real
hermes-board-pause.sh on a temporary file):
  nix shell nixpkgs#python3 nixpkgs#bash nixpkgs#coreutils nixpkgs#gnugrep -c python3 hosts/common/optional/services/hermes-trial-hold.test.py
"""

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).parent
SSH = """#!/usr/bin/env bash
[ ! -e "$FAKE/down" ] || exit 255
case "${!#}" in
ls*) cat "$FAKE/queue" ;;
systemctl*) cat "$FAKE/there" ;;
esac
"""
SYSTEMCTL = '#!/usr/bin/env bash\ncat "$FAKE/here"\n'


class TrialHold(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.env = dict(
            os.environ,
            FAKE=str(self.dir),
            PATH=f"{self.dir}/bin:{os.environ['PATH']}",
            HERMES_BOARD_PAUSE_FILE=str(self.dir / "pause"),
            TRIAL_HOLD_POLL="0.1",
            TRIAL_HOLD_MARGIN="0",
        )
        self.put("queue", "example-q6.json")
        self.put("there", "inactive")
        self.put("here", "inactive")
        (self.dir / "bin").mkdir()
        pause = (HERE / "hermes-board-pause.sh").read_text()
        for name, text in {
            "ssh": SSH,
            "systemctl": SYSTEMCTL,
            "hermes-board-pause": "#!/usr/bin/env bash\n" + pause,
        }.items():
            (self.dir / "bin" / name).write_text(text)
            (self.dir / "bin" / name).chmod(0o755)

    def put(self, name, text):
        (self.dir / f"{name}.new").write_text(text + "\n")
        (self.dir / f"{name}.new").rename(self.dir / name)

    def pause(self, *args):
        cmd = ["hermes-board-pause", *args]
        return subprocess.run(
            cmd, env=self.env, capture_output=True, text=True
        ).stdout.strip()

    def start(self, seconds_to_trial=2):
        at = time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(time.time() + seconds_to_trial)
        )
        script = HERE / "hermes-trial-hold.sh"
        job = subprocess.Popen(
            ["bash", str(script), "gpu-box", at, "10"],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.addCleanup(job.stdout.close)
        self.addCleanup(job.wait)
        self.addCleanup(job.kill)
        return job

    def until(self, check):
        end = time.time() + 10
        while not check():
            self.assertLess(time.time(), end, "timed out")
            time.sleep(0.05)

    def held(self):
        return "(model trial on gpu-box)" in self.pause("status")

    def finish(self, job):
        out, _ = job.communicate(timeout=10)
        self.assertEqual(job.returncode, 0, out)
        return out

    def test_no_trial_queued_holds_nothing(self):
        self.put("queue", "")
        self.assertIn("no hold", self.finish(self.start()))
        self.assertEqual(self.pause("status"), "not paused")

    def test_host_down_holds_nothing(self):
        self.put("down", "")
        self.assertIn("does not answer", self.finish(self.start()))
        self.assertEqual(self.pause("status"), "not paused")

    def test_held_before_and_during_the_trial_then_lifted(self):
        job = self.start()
        self.until(self.held)  # although nothing runs there yet
        for state in ("activating", "active", "deactivating"):
            self.put("there", state)
            time.sleep(1)
            self.assertTrue(self.held(), state)
        self.assertIsNone(job.poll())
        self.put("there", "inactive")
        self.finish(job)
        self.assertEqual(self.pause("status"), "not paused")

    def test_host_lost_during_the_trial_keeps_the_hold(self):
        job = self.start(1)
        self.until(self.held)
        self.put("down", "")
        time.sleep(2)
        self.assertTrue(self.held())
        (self.dir / "down").unlink()
        self.finish(job)
        self.assertEqual(self.pause("status"), "not paused")

    def test_own_trial_still_running_keeps_the_hold(self):
        self.put("here", "active")
        job = self.start(1)
        time.sleep(2)
        self.assertTrue(self.held())
        self.put("here", "failed")
        self.finish(job)
        self.assertEqual(self.pause("status"), "not paused")

    def test_someone_elses_pause_is_left_alone(self):
        self.pause("5h", "maintenance")
        self.finish(self.start(1))
        self.assertIn("(maintenance)", self.pause("status"))

    def test_holds_once_someone_elses_pause_ends(self):
        self.pause("5h", "maintenance")
        job = self.start(3)
        time.sleep(0.5)
        self.assertIn("(maintenance)", self.pause("status"))
        self.pause("off")
        self.until(self.held)
        self.finish(job)

    def test_lifted_by_hand_is_not_set_again(self):
        job = self.start()
        self.until(self.held)
        self.pause("off")
        time.sleep(0.5)
        self.assertEqual(self.pause("status"), "not paused")
        self.finish(job)


if __name__ == "__main__":
    unittest.main()
