#!/usr/bin/env python3
"""Tests for transcode-memory-boost.sh: raise the transcoders' memory caps only
while ComfyUI is idle and an encode runs.

Run: nix shell nixpkgs#python3 nixpkgs#bash nixpkgs#jq nixpkgs#gawk nixpkgs#coreutils -c python3 -I hosts/common/optional/services/transcode-memory-boost.test.py

Offline: fake `systemctl` and `curl` on PATH record what the script asks for;
/proc/meminfo is a file in a temporary directory.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("transcode-memory-boost.sh")
GIB = 1024**3

FAKE_SYSTEMCTL = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_DIR/systemctl.log"
if [ "$1" = show ]; then cat "$FAKE_DIR/mem-${@: -1}" 2>/dev/null || echo "[not set]"; fi
"""
FAKE_CURL = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_DIR/curl.log"
case "$*" in
  */free*) exit 0 ;;
  *) [ -f "$FAKE_DIR/queue" ] || exit 7; cat "$FAKE_DIR/queue" ;;
esac
"""
IDLE = '{"queue_running": [], "queue_pending": []}'
BUSY = '{"queue_running": [[1, "x"]], "queue_pending": []}'


class Boost(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.d = Path(self.tmp.name)
        (d / "bin").mkdir()
        for name, body in (("systemctl", FAKE_SYSTEMCTL), ("curl", FAKE_CURL)):
            (d / "bin" / name).write_text(body)
            (d / "bin" / name).chmod(0o755)
        self.meminfo(30)

    def tearDown(self):
        self.tmp.cleanup()

    def meminfo(self, avail_gib):
        (self.d / "meminfo").write_text(f"MemTotal: 65000000 kB\nMemAvailable: {avail_gib * 1024 * 1024} kB\n")

    def encode(self, gib, unit="nzbget-to-management"):
        (self.d / f"mem-{unit}").write_text(f"{gib * GIB}\n")

    def queue(self, text):
        (self.d / "queue").write_text(text)

    def run_once(self, idle_seconds=0, mode="--once"):
        env = dict(os.environ, PATH=f"{self.d / 'bin'}:{os.environ['PATH']}", FAKE_DIR=str(self.d),
                   UNITS="nzbget-to-management stash-video-convert", BASE_HIGH="28G", BASE_MAX="29G",
                   STATE_DIR=str(self.d / "state"), MEMINFO=str(self.d / "meminfo"),
                   IDLE_SECONDS=str(idle_seconds))
        r = subprocess.run(["bash", str(SCRIPT), mode], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def caps(self):
        log = (self.d / "systemctl.log").read_text() if (self.d / "systemctl.log").exists() else ""
        sets = [line for line in log.splitlines() if line.startswith("set-property")]
        return sets[-1] if sets else ""

    def freed(self):
        log = (self.d / "curl.log").read_text() if (self.d / "curl.log").exists() else ""
        return "/free" in log

    def test_idle_with_encode_frees_then_raises(self):
        self.queue(IDLE)
        self.encode(22)
        self.run_once()
        self.assertTrue(self.freed(), "ComfyUI must be asked to unload first")
        self.meminfo(34)  # after /free
        self.run_once()
        # 22 used + 34 available - 6 reserve = 50, capped at 48.
        self.assertIn("MemoryHigh=47G MemoryMax=48G", self.caps())

    def test_busy_restores_base(self):
        self.queue(IDLE)
        self.encode(22)
        self.run_once()
        self.run_once()
        self.queue(BUSY)
        self.run_once()
        self.assertIn("MemoryHigh=28G MemoryMax=29G", self.caps())

    def test_unreachable_comfyui_keeps_base(self):
        self.encode(22)
        self.run_once()
        self.assertIn("MemoryMax=29G", self.caps())
        self.assertFalse(self.freed())

    def test_no_encode_no_free(self):
        self.queue(IDLE)
        self.run_once()
        self.run_once()
        self.assertFalse(self.freed(), "nothing to make room for")
        self.assertIn("MemoryMax=29G", self.caps())

    def test_waits_for_the_idle_period(self):
        self.queue(IDLE)
        self.encode(22)
        self.run_once(idle_seconds=600)
        self.assertFalse(self.freed())

    def test_restore_puts_base_back_even_when_raised(self):
        self.queue(IDLE)
        self.encode(22)
        self.run_once()
        self.run_once()
        self.run_once(mode="--restore")
        self.assertIn("MemoryHigh=28G MemoryMax=29G", self.caps())

    def test_not_enough_memory_stays_at_base(self):
        self.queue(IDLE)
        self.encode(10)
        self.run_once()
        self.meminfo(20)  # 10 + 20 - 6 = 24 < 29
        self.run_once()
        self.assertIn("MemoryMax=29G", self.caps())

    def test_two_encodes_stay_at_base(self):
        # Each unit gets the raised cap, so two encodes could each grow to it
        # and fill memory together (2026-12-19: one started before the shared
        # lock existed and ran beside the other).
        self.queue(IDLE)
        self.encode(22)
        self.encode(12, unit="stash-video-convert")
        self.run_once()
        self.meminfo(34)
        self.run_once()
        self.assertIn("MemoryHigh=28G MemoryMax=29G", self.caps())
        self.assertFalse(self.freed(), "no room to make for two encodes")

    def test_small_changes_keep_the_raised_cap(self):
        # 2026-12-20: free memory moving across a GiB boundary flipped the
        # caps between 38G and 39G about 150 times an hour.
        self.queue(IDLE)
        self.encode(22)
        self.run_once()
        self.meminfo(22)  # 22 + 22 - 6 = 38
        self.run_once()
        self.assertIn("MemoryMax=38G", self.caps())
        self.meminfo(23)  # 39: within the margin, keep 38
        self.run_once()
        self.assertIn("MemoryMax=38G", self.caps())
        self.meminfo(21)  # 37: within the margin, keep 38
        self.run_once()
        self.assertIn("MemoryMax=38G", self.caps())
        self.meminfo(24)  # 40: move
        self.run_once()
        self.assertIn("MemoryMax=40G", self.caps())


if __name__ == "__main__":
    unittest.main()
