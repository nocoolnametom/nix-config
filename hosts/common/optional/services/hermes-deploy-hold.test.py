"""Tests for hermes-deploy-hold.sh, which confirms a waiting comin deploy.

Run: nix shell nixpkgs#python3 nixpkgs#bash nixpkgs#jq nixpkgs#coreutils -c python3 -I hosts/common/optional/services/hermes-deploy-hold.test.py

Offline, in a temporary directory: fake `comin` and `hermes-cards-running`
first on PATH, and two fake system trees whose unit files are links into a
fake store, the way /run/current-system and a new generation look.
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("hermes-deploy-hold.sh")


class DeployHold(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.store = self.root / "store"
        self.store.mkdir()
        self.accepted = self.root / "accepted"
        self.running = 2
        self.current = self.system("current", {"hermes-agent.service": "agent-v1", "nginx.service": "nginx-v1"})
        self.new = None
        # comin: `status --json` names the new generation; `confirmation accept`
        # records the call and answers like the real one.
        self.fake(
            "comin",
            f"""
            if [ "$1" = status ]; then cat "{self.root}/status.json"; exit 0; fi
            if [ "$1 $2" = "confirmation accept" ]; then
              touch "{self.accepted}"; echo "generation abc has been accepted"; exit 0
            fi
            exit 2
            """,
        )
        self.fake("hermes-cards-running", f'cat "{self.root}/running"')

    def tearDown(self):
        self.tmp.cleanup()

    def fake(self, name, body):
        path = self.bin / name
        path.write_text("#!/usr/bin/env bash\nset -eu\n" + body)
        path.chmod(0o755)

    def system(self, name, units):
        """A system tree whose etc/systemd/system/<unit> links into the store."""
        tree = self.root / name / "etc/systemd/system"
        tree.mkdir(parents=True)
        for unit, version in units.items():
            target = self.store / f"unit-{version}" / unit
            target.parent.mkdir(exist_ok=True)
            target.write_text(f"[Unit]\nDescription={version}\n")
            (tree / unit).symlink_to(target)
        return self.root / name

    def run_hold(self, units="hermes-agent.service"):
        out_path = str(self.new) if self.new else None
        (self.root / "status.json").write_text(json.dumps({"builder": {"generation": {"out_path": out_path}}}))
        (self.root / "running").write_text(f"{self.running}\n")
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", HOLD_UNITS=units, CURRENT_SYSTEM=str(self.current))
        run = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        return self.accepted.exists(), run.stdout

    def test_deploy_that_leaves_hermes_alone_goes_ahead_while_cards_run(self):
        # The 2026-12-21 case: a smeagol-only change waited the full 30 min
        # on barliman because cards were running.
        self.new = self.system("new", {"hermes-agent.service": "agent-v1", "nginx.service": "nginx-v2"})
        accepted, out = self.run_hold()
        self.assertTrue(accepted)
        self.assertIn("restarts none of hermes-agent.service", out)

    def test_deploy_that_restarts_hermes_waits_while_cards_run(self):
        self.new = self.system("new", {"hermes-agent.service": "agent-v2", "nginx.service": "nginx-v1"})
        self.assertEqual(self.run_hold(), (False, ""))

    def test_deploy_that_restarts_hermes_goes_ahead_on_an_empty_board(self):
        self.new = self.system("new", {"hermes-agent.service": "agent-v2"})
        self.running = 0
        accepted, out = self.run_hold()
        self.assertTrue(accepted)
        self.assertIn("no card running", out)

    def test_unit_missing_on_either_side_counts_as_changed(self):
        self.new = self.system("new", {"nginx.service": "nginx-v1"})
        self.assertEqual(self.run_hold(), (False, ""))

    def test_any_listed_unit_changing_waits(self):
        self.new = self.system("new", {"hermes-agent.service": "agent-v1", "nginx.service": "nginx-v2"})
        self.assertEqual(self.run_hold("hermes-agent.service nginx.service"), (False, ""))

    def test_new_generation_not_built_yet_waits(self):
        self.new = self.root / "not-built"
        self.assertEqual(self.run_hold(), (False, ""))

    def test_card_count_unreadable_waits(self):
        self.new = self.system("new", {"hermes-agent.service": "agent-v2"})
        self.fake("hermes-cards-running", "exit 1")
        self.assertEqual(self.run_hold(), (False, ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
