#!/usr/bin/env python3
"""Regression test for the nzbget transcoding daemon script.

Runs the standalone script (modules/nixos/nzbget-to-management.sh) against a
fixture input root, with fake HandBrakeCLI/inotifywait on PATH.

Usage:
    python3 nzbget-to-management.test.py

Offline: temp dirs only; nothing touches a real pipeline.

Exit 0 = every scenario passes. Exit 1 otherwise.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "modules" / "nixos" / "nzbget-to-management.sh"
FAKE_BASH = shutil.which("bash") or "/bin/sh"


def attempts_key(full_path: Path) -> str:
    import hashlib
    return hashlib.sha256(str(full_path).encode()).hexdigest()

FAKE_HANDBRAKE_TEMPLATE = r"""#!__BASH__
# Fake HandBrakeCLI: exits non-zero when the -i basename is in FAKE_FAIL_ENCODE;
# exits 137 when it is in FAKE_OOM_KILL; SIGKILLs its parent (the daemon) when
# it is in FAKE_KILL_DAEMON, as the OOM killer stopping the whole unit does;
# otherwise writes the -o output.
INPUT=""; OUTPUT=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    -i) INPUT="$2"; shift 2;;
    -o) OUTPUT="$2"; shift 2;;
    *) shift;;
  esac
done
base=$(basename "$INPUT")
IFS=',' read -ra bad <<< "${FAKE_FAIL_ENCODE:-}"
for b in "${bad[@]}"; do
  [[ "$b" == "$base" ]] && { echo "[fake HandBrake] $base encode failed" >&2; exit 1; }
done
IFS=',' read -ra kd <<< "${FAKE_KILL_DAEMON:-}"
for b in "${kd[@]}"; do
  [[ "$b" == "$base" ]] && { kill -9 "$PPID"; exit 137; }
done
IFS=',' read -ra oom <<< "${FAKE_OOM_KILL:-}"
for b in "${oom[@]}"; do
  [[ "$b" == "$base" ]] && { echo "[fake HandBrake] $base killed by kernel OOM killer" >&2; exit 137; }
done
mkdir -p "$(dirname "$OUTPUT")"
printf 'converted data for %s\n' "$base" > "$OUTPUT"
exit 0
"""

FAKE_DF_TEMPLATE = r"""#!__BASH__
# Fake df for `df -B1 --output=avail DIR`: reports FAKE_DF_AVAIL bytes free
# (default: plenty).
echo "Avail"
echo "${FAKE_DF_AVAIL:-999999999999999}"
"""


def make_fixture(root: Path) -> dict:
    input_root = root / "input"
    transcode = root / "transcode"
    final = root / "finished"
    for d in (input_root, transcode, final):
        d.mkdir(parents=True)
    return {
        "root": root, "input": input_root, "transcode": transcode,
        "final": final, "registry": root / "transcoded.log",
    }


def add_video(fixture: dict, filename: str, content: bytes = b"a video"):
    (fixture["input"] / filename).write_bytes(content)


def make_fake_bin(root: Path) -> Path:
    fake_bin = root / "fakebin"
    fake_bin.mkdir(exist_ok=True)
    (fake_bin / "HandBrakeCLI").write_text(FAKE_HANDBRAKE_TEMPLATE.replace("__BASH__", FAKE_BASH))
    (fake_bin / "HandBrakeCLI").chmod(0o755)
    (fake_bin / "df").write_text(FAKE_DF_TEMPLATE.replace("__BASH__", FAKE_BASH))
    (fake_bin / "df").chmod(0o755)
    return fake_bin


def run_daemon(script: Path, fixture: dict, extra_env: dict):
    env = dict(os.environ)
    env["PATH"] = f"{make_fake_bin(fixture['root'])}:{os.environ['PATH']}"
    env["INPUT_ROOT"] = str(fixture["input"])
    env["TRANSCODE_DIR"] = str(fixture["transcode"])
    env["FINAL_DIR"] = str(fixture["final"])
    env["PRESET_FILE"] = str(fixture["root"] / "preset.json")
    env["PRESET_NAME"] = "TestPreset"
    env["REGISTRY_FILE"] = str(fixture["registry"])
    env["MAX_PASSES"] = "1"
    env.setdefault("STABILITY_WAIT_SECS", "0")
    # Fixture-local lock path: offline tests must never own the production
    # /tmp/transcode_daemon.lock (a live daemon would then see tests as a
    # running instance, or vice versa).
    env["LOCK_FILE"] = str(root := fixture["root"]) + "/transcode_daemon.lock"
    # No retry delay unless a test asks for one.
    env["RETRY_DELAY"] = "0"
    env["MAX_ATTEMPTS"] = "3"
    env["RESOURCE_WAIT"] = "0"
    env.update(extra_env)
    return subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, timeout=120,
    )


def attempts_file(fixture: dict, basename: str) -> Path:
    return fixture["transcode"] / f"{attempts_key(fixture['input'] / basename)}.attempts"


def interrupts_file(fixture: dict, basename: str) -> Path:
    return fixture["transcode"] / f"{attempts_key(fixture['input'] / basename)}.interrupts"


def count(path: Path) -> int:
    return int(path.read_text().strip()) if path.exists() else 0


def lock_file(fixture: dict, basename: str) -> Path:
    return fixture["transcode"] / f"{Path(basename).stem}.inprogress"


def full_input_path(fixture: dict, relative: str) -> Path:
    return fixture["input"] / relative


def failed_file(fixture: dict, basename: str) -> Path:
    return fixture["transcode"] / "failed" / basename


def test_given_up_after_n_failures():
    """(a) A file killed N times is moved aside/logged and not retried later."""
    with tempfile.TemporaryDirectory() as td:
        fixture = make_fixture(Path(td))
        add_video(fixture, "aaa-bad.mp4")
        env = {"FAKE_FAIL_ENCODE": "aaa-bad.mp4", "MAX_ATTEMPTS": "3"}
        for i in range(1, 4):
            proc = run_daemon(SCRIPT, fixture, env)
            assert proc.returncode == 0, f"attempt {i}: {proc.stderr}"
            if i < 3:
                assert list(fixture["input"].glob("aaa-bad.mp4")), f"attempt {i}: file must be kept for retry"
                assert attempts_file(fixture, "aaa-bad.mp4").exists(), f"attempt {i}: counter must exist"
                assert int(attempts_file(fixture, "aaa-bad.mp4").read_text().strip()) == i
            else:
                assert not list(fixture["input"].glob("aaa-bad.mp4")), "attempt 3: file must move aside"
        assert "Giving up on" in proc.stderr, f"give-up must be logged: {proc.stderr!r}"
        assert not attempts_file(fixture, "aaa-bad.mp4").exists(), "counter must be removed on give-up"
        assert failed_file(fixture, "aaa-bad.mp4").exists(), "file must be in the failed dir"
        # The next pass must find nothing to do: do not retry.
        proc = run_daemon(SCRIPT, fixture, env)
        assert proc.returncode == 0
        assert "No videos to process" in proc.stdout


def test_stale_inprogress_lock_removed():
    """(b) A stale .inprogress lock is removed on startup, so the file is retried."""
    with tempfile.TemporaryDirectory() as td:
        fixture = make_fixture(Path(td))
        add_video(fixture, "bbb-locked.mkv")
        # Simulate a daemon that was hard-killed between touch and cleanup:
        # the lock is left behind while the input is still present.
        lock_file(fixture, "bbb-locked.mkv").write_text("")
        proc = run_daemon(SCRIPT, fixture, {})
        assert proc.returncode == 0, proc.stderr
        assert not lock_file(fixture, "bbb-locked.mkv").exists(), "stale lock must be removed at startup"
        assert list(fixture["final"].glob("bbb-locked.webm")), "the file must be retried and completed"
        # The registry must record the transcoded input.
        registry = fixture["registry"].read_text() if fixture["registry"].exists() else ""
        assert "bbb-locked.mkv" in registry


def test_oom_backoff_and_bound():
    """(c) OOM kills count as interruptions, bounded by MAX_INTERRUPTIONS."""
    with tempfile.TemporaryDirectory() as td:
        fixture = make_fixture(Path(td))
        add_video(fixture, "ccc-oom.mp4")
        env = {"FAKE_OOM_KILL": "ccc-oom.mp4", "MAX_INTERRUPTIONS": "2", "RETRY_DELAY": "0"}
        proc = run_daemon(SCRIPT, fixture, env)
        assert proc.returncode == 0, proc.stderr
        assert list(fixture["input"].glob("ccc-oom.mp4")), "interruption 1 must keep the file for retry"
        assert count(interrupts_file(fixture, "ccc-oom.mp4")) == 1, "interruption 1 must be counted"
        proc = run_daemon(SCRIPT, fixture, env)
        assert proc.returncode == 0, proc.stderr
        assert not list(fixture["input"].glob("ccc-oom.mp4")), "after the bound the file must be moved aside"
        assert failed_file(fixture, "ccc-oom.mp4").exists()
        assert not interrupts_file(fixture, "ccc-oom.mp4").exists()
        assert not attempts_file(fixture, "ccc-oom.mp4").exists()


def test_oom_kill_is_not_a_failed_attempt():
    """(k) An OOM kill (exit 137) does not use up a failed attempt: with
    MAX_ATTEMPTS=1 the file is kept for a retry, not moved aside."""
    with tempfile.TemporaryDirectory() as td:
        fixture = make_fixture(Path(td))
        add_video(fixture, "kkk-oom.mp4")
        proc = run_daemon(SCRIPT, fixture, {"FAKE_OOM_KILL": "kkk-oom.mp4", "MAX_ATTEMPTS": "1"})
        assert proc.returncode == 0, proc.stderr
        assert list(fixture["input"].glob("kkk-oom.mp4")), "an OOM kill must keep the file for retry"
        assert not failed_file(fixture, "kkk-oom.mp4").exists(), "an OOM kill must not move the file aside"
        assert count(attempts_file(fixture, "kkk-oom.mp4")) == 0, "an OOM kill is not a failed attempt"


def test_daemon_killed_mid_encode_is_not_a_failed_attempt():
    """(l) The OOM killer stopping the whole unit mid-encode leaves an
    interruption behind, not a failed attempt; the next run encodes the file
    and clears both counters."""
    with tempfile.TemporaryDirectory() as td:
        fixture = make_fixture(Path(td))
        add_video(fixture, "lll-unitkill.mp4")
        proc = run_daemon(SCRIPT, fixture, {"FAKE_KILL_DAEMON": "lll-unitkill.mp4", "MAX_ATTEMPTS": "1"})
        assert proc.returncode == -9, f"the fake must have SIGKILLed the daemon: {proc.returncode}"
        assert count(attempts_file(fixture, "lll-unitkill.mp4")) == 0, "a killed unit is not a failed attempt"
        assert count(interrupts_file(fixture, "lll-unitkill.mp4")) == 1, "a killed unit is an interruption"
        proc = run_daemon(SCRIPT, fixture, {"MAX_ATTEMPTS": "1"})
        assert proc.returncode == 0, proc.stderr
        assert list(fixture["final"].glob("lll-unitkill.webm")), "the next run must encode the file"
        assert not interrupts_file(fixture, "lll-unitkill.mp4").exists()
        assert not attempts_file(fixture, "lll-unitkill.mp4").exists()


def test_disk_full_failure_is_not_a_failed_attempt():
    """(m) An encode that fails with the disk full counts as an interruption,
    not a failed attempt."""
    with tempfile.TemporaryDirectory() as td:
        fixture = make_fixture(Path(td))
        add_video(fixture, "mmm-full.mp4")
        env = {"FAKE_FAIL_ENCODE": "mmm-full.mp4", "FAKE_DF_AVAIL": "1000", "MAX_ATTEMPTS": "1"}
        proc = run_daemon(SCRIPT, fixture, env)
        assert proc.returncode == 0, proc.stderr
        assert list(fixture["input"].glob("mmm-full.mp4")), "a full disk must keep the file for retry"
        assert count(attempts_file(fixture, "mmm-full.mp4")) == 0, "a full disk is not a failed attempt"
        assert count(interrupts_file(fixture, "mmm-full.mp4")) == 1
        assert "disk full" in proc.stderr, proc.stderr


def test_memory_floor_defers_encode():
    """(n) Below MIN_AVAILABLE_MEM_GB the encode is not started and nothing is
    counted; with enough memory it runs."""
    with tempfile.TemporaryDirectory() as td:
        fixture = make_fixture(Path(td))
        add_video(fixture, "nnn-mem.mp4")
        meminfo = fixture["root"] / "meminfo"
        meminfo.write_text("MemTotal: 65000000 kB\nMemAvailable: 8000000 kB\n")
        env = {"MIN_AVAILABLE_MEM_GB": "24", "MEMINFO_FILE": str(meminfo)}
        proc = run_daemon(SCRIPT, fixture, env)
        assert proc.returncode == 0, proc.stderr
        assert "Not starting" in proc.stdout and "available memory" in proc.stdout, proc.stdout
        assert not list(fixture["final"].glob("nnn-mem.webm")), "must not encode below the memory floor"
        assert not interrupts_file(fixture, "nnn-mem.mp4").exists()
        assert not attempts_file(fixture, "nnn-mem.mp4").exists()
        meminfo.write_text("MemTotal: 65000000 kB\nMemAvailable: 40000000 kB\n")
        proc = run_daemon(SCRIPT, fixture, env)
        assert proc.returncode == 0, proc.stderr
        assert list(fixture["final"].glob("nnn-mem.webm")), "must encode once memory is available"


def test_unreadable_memory_defers_encode():
    """A failed memory read must not look like 0 GiB of a successful read, and
    must not start an encode."""
    with tempfile.TemporaryDirectory() as td:
        fixture = make_fixture(Path(td))
        add_video(fixture, "mem-unread.mp4")
        fake = make_fake_bin(fixture["root"])
        (fake / "awk").write_text("#!/bin/sh\nexit 127\n")
        (fake / "awk").chmod(0o755)
        proc = run_daemon(SCRIPT, fixture, {"MIN_AVAILABLE_MEM_GB": "24"})
        assert proc.returncode == 0, proc.stderr
        assert "could not read available memory" in proc.stdout, proc.stdout
        assert "0 GiB" not in proc.stdout, proc.stdout
        assert not list(fixture["final"].glob("mem-unread.webm"))


def test_disk_floor_defers_encode():
    """(o) Without room for the input's size plus MIN_FREE_DISK_GB the encode
    is not started and nothing is counted."""
    with tempfile.TemporaryDirectory() as td:
        fixture = make_fixture(Path(td))
        add_video(fixture, "ooo-disk.mp4")
        env = {"MIN_FREE_DISK_GB": "20", "FAKE_DF_AVAIL": str(10 * 1024**3)}
        proc = run_daemon(SCRIPT, fixture, env)
        assert proc.returncode == 0, proc.stderr
        assert "Not starting" in proc.stdout and "free disk" in proc.stdout, proc.stdout
        assert not list(fixture["final"].glob("ooo-disk.webm"))
        assert not interrupts_file(fixture, "ooo-disk.mp4").exists()
        env["FAKE_DF_AVAIL"] = str(30 * 1024**3)
        proc = run_daemon(SCRIPT, fixture, env)
        assert list(fixture["final"].glob("ooo-disk.webm")), "must encode once there is room"




def test_duplicate_basenames_tracked_independently():
    """(d) Two files with the same basename in different subdirectories have
    independent attempt counters and land in the failed dir under unique names."""
    with tempfile.TemporaryDirectory() as td:
        fixture = make_fixture(Path(td))
        for sub in ("a", "b"):
            d = fixture["input"] / sub
            d.mkdir()
            (d / "same.mp4").write_bytes(b"a video")
        env = {"FAKE_FAIL_ENCODE": "same.mp4", "MAX_ATTEMPTS": "2"}
        for i in range(1, 3):
            proc = run_daemon(SCRIPT, fixture, env)
            assert proc.returncode == 0, f"attempt {i}: {proc.stderr}"
        # Both inputs were moved aside; failed dir holds both, names disambiguated.
        failed_files = sorted(f.name for f in (fixture["transcode"] / "failed").glob("same*"))
        assert len(failed_files) == 2, f"expected two disambiguated failed files: {failed_files}"
        assert set(failed_files) == {"same.mp4", "same.mp4.1"}, failed_files
        # No counters left behind for the two files.
        assert not list(fixture["transcode"].glob("*.attempts"))
        # The next pass finds nothing left to do.
        proc = run_daemon(SCRIPT, fixture, env)
        assert "No videos to process" in proc.stdout


def test_recovery_gives_up_when_bound_already_reached():
    """(e) A run interrupted after persisting the bound must not encode again:
    the saved count is enforced on the next run and the file is moved aside."""
    with tempfile.TemporaryDirectory() as td:
        fixture = make_fixture(Path(td))
        add_video(fixture, "eee-recovered.mp4")
        # Simulate a daemon hard-killed mid-encode after the count was written.
        fixture["transcode"].mkdir(exist_ok=True)
        key = attempts_key(fixture["input"] / "eee-recovered.mp4")
        (fixture["transcode"] / f"{key}.attempts").write_text("3\n")
        # The fake would SUCCEED — it must never be called.
        proc = run_daemon(SCRIPT, fixture, {"MAX_ATTEMPTS": "3"})
        assert proc.returncode == 0, proc.stderr
        assert "Giving up" in proc.stderr
        assert not list(fixture["input"].glob("eee-recovered.mp4")), "bound file must be moved aside"
        assert list((fixture["transcode"] / "failed").glob("eee-recovered.mp4"))
        assert "eee-recovered.mp4" not in (fixture["registry"].read_text() if fixture["registry"].exists() else ""), "bound file must never be marked transcoded"
        assert not (fixture["transcode"] / f"{key}.attempts").exists(), "counter must be cleared on give-up"


def test_attempts_persisted_before_launch():
    """(f) A failed first pass leaves the failed-attempt counter at exactly 1
    and the interruption counter put back to 0."""
    with tempfile.TemporaryDirectory() as td:
        fixture = make_fixture(Path(td))
        add_video(fixture, "fff-persist.mp4")
        proc = run_daemon(SCRIPT, fixture, {"FAKE_FAIL_ENCODE": "fff-persist.mp4", "MAX_ATTEMPTS": "3"})
        assert proc.returncode == 0, proc.stderr
        key = attempts_key(fixture["input"] / "fff-persist.mp4")
        assert int((fixture["transcode"] / f"{key}.attempts").read_text().strip()) == 1
        assert count(fixture["transcode"] / f"{key}.interrupts") == 0


def test_retry_delay_only_after_a_failed_encode():
    """(g) A failed encode that will be retried waits RETRY_DELAY before the
    next file (the daemon survives, so systemd's backoff never applies); a
    good encode and a given-up file don't wait."""
    with tempfile.TemporaryDirectory() as td:
        fixture = make_fixture(Path(td))
        add_video(fixture, "ggg-bad.mp4")
        proc = run_daemon(SCRIPT, fixture, {"FAKE_FAIL_ENCODE": "ggg-bad.mp4", "RETRY_DELAY": "1"})
        assert "Waiting 1s after the failed encode" in proc.stdout, proc.stdout
    with tempfile.TemporaryDirectory() as td:
        fixture = make_fixture(Path(td))
        add_video(fixture, "ggg-good.mp4")
        proc = run_daemon(SCRIPT, fixture, {"RETRY_DELAY": "1"})
        assert proc.returncode == 0, proc.stderr
        assert "Waiting" not in proc.stdout, proc.stdout
    with tempfile.TemporaryDirectory() as td:
        fixture = make_fixture(Path(td))
        add_video(fixture, "ggg-last.mp4")
        proc = run_daemon(SCRIPT, fixture, {"FAKE_FAIL_ENCODE": "ggg-last.mp4", "MAX_ATTEMPTS": "1", "RETRY_DELAY": "1"})
        assert "Giving up on" in proc.stderr, proc.stderr
        assert "Waiting" not in proc.stdout, proc.stdout


def test_dot_prefixed_input_root_processed():
    """(h) A video under an input root that itself sits under a dot-prefixed
    ancestor is discovered and processed; hidden files, hidden dirs and
    _unpack dirs under it stay excluded. Regression: the discovery find
    matched every file against */.* because of the root's own path, so an
    input root under a dot-prefixed ancestor was never processed."""
    # Dot-free temp dir: the dot-prefixed ancestor is created by the test
    # itself, never inherited from TMPDIR.
    with tempfile.TemporaryDirectory(dir="/tmp") as td:
        root = Path(td)
        input_root = root / ".dot" / "td" / "input"
        input_root.mkdir(parents=True)
        transcode = root / "transcode"
        final = root / "finished"
        transcode.mkdir()
        final.mkdir()
        fixture = {
            "root": root, "input": input_root, "transcode": transcode,
            "final": final, "registry": root / "transcoded.log",
        }
        add_video(fixture, "hhh-dotroot.mp4")
        # Entries that must stay excluded even under a dot-prefixed root.
        (input_root / ".hhh-hidden.mp4").write_bytes(b"a video")
        hidden_dir = input_root / ".hhhidendir"
        hidden_dir.mkdir()
        (hidden_dir / "inside.mp4").write_bytes(b"a video")
        unpack_dir = input_root / "_unpack"
        unpack_dir.mkdir()
        (unpack_dir / "partial.mp4").write_bytes(b"a video")
        proc = run_daemon(SCRIPT, fixture, {})
        assert proc.returncode == 0, proc.stderr
        final_names = sorted(p.name for p in final.iterdir())
        assert final_names == ["hhh-dotroot.webm"], \
            f"file under a dot-prefixed input root must be processed and nothing else: {final_names}"
        registry = fixture["registry"].read_text() if fixture["registry"].exists() else ""
        assert str(input_root / "hhh-dotroot.mp4") in registry, \
            "processed input must be recorded in the registry"
        # The excluded entries were not touched.
        for kept in (
            input_root / ".hhh-hidden.mp4",
            hidden_dir / "inside.mp4",
            unpack_dir / "partial.mp4",
        ):
            assert kept.exists(), f"{kept} must stay excluded and untouched"


def test_hidden_input_root_with_glob_chars_processed():
    """(i) A hidden input root whose own name contains glob characters
    (.queue[1]) is processed: the old discovery guarded the prune with
    `! -path "$INPUT_ROOT"`, but find -path matches the root against a
    glob built from its own text, so the brackets matched a single '1'
    instead of the literal '[1]' in the path and the root pruned itself,
    discovering none of its videos. -mindepth 1 exempts only the starting
    directory. Hidden files/dirs and _unpack below it stay excluded."""
    # Dot-free temp dir: the dot-prefixed root is created by the test
    # itself, never inherited from TMPDIR.
    with tempfile.TemporaryDirectory(dir="/tmp") as td:
        root = Path(td)
        input_root = root / ".queue[1]"
        input_root.mkdir()
        transcode = root / "transcode"
        final = root / "finished"
        transcode.mkdir()
        final.mkdir()
        fixture = {
            "root": root, "input": input_root, "transcode": transcode,
            "final": final, "registry": root / "transcoded.log",
        }
        add_video(fixture, "iii-globroot.mp4")
        # Entries that must stay excluded even under a hidden glob root.
        (input_root / ".iii-hidden.mp4").write_bytes(b"a video")
        hidden_dir = input_root / ".iiihiddendir"
        hidden_dir.mkdir()
        (hidden_dir / "inside.mp4").write_bytes(b"a video")
        unpack_dir = input_root / "_unpack"
        unpack_dir.mkdir()
        (unpack_dir / "partial.mp4").write_bytes(b"a video")
        proc = run_daemon(SCRIPT, fixture, {})
        assert proc.returncode == 0, proc.stderr
        final_names = sorted(p.name for p in final.iterdir())
        assert final_names == ["iii-globroot.webm"], \
            f"video under a hidden glob-char input root must be processed and nothing else: {final_names}"
        registry = fixture["registry"].read_text() if fixture["registry"].exists() else ""
        assert str(input_root / "iii-globroot.mp4") in registry, \
            "processed input must be recorded in the registry"
        for kept in (
            input_root / ".iii-hidden.mp4",
            hidden_dir / "inside.mp4",
            unpack_dir / "partial.mp4",
        ):
            assert kept.exists(), f"{kept} must stay excluded and untouched"


def test_glob_char_input_root_does_not_unhide_subdirs():
    """(j) A non-hidden input root containing glob characters (queue*)
    still prunes its hidden subdirectories: the old `! -path "$INPUT_ROOT"`
    guard matched the root's own glob against the hidden dirs' paths and
    exempted them from the prune, so videos inside them were transcoded
    even though they should be excluded."""
    with tempfile.TemporaryDirectory(dir="/tmp") as td:
        root = Path(td)
        input_root = root / "queue*"
        input_root.mkdir()
        transcode = root / "transcode"
        final = root / "finished"
        transcode.mkdir()
        final.mkdir()
        fixture = {
            "root": root, "input": input_root, "transcode": transcode,
            "final": final, "registry": root / "transcoded.log",
        }
        add_video(fixture, "jjj-star.mp4")
        # Entries that must stay excluded under a glob-char root.
        (input_root / ".jjj-hidden.mp4").write_bytes(b"a video")
        hidden_dir = input_root / ".jjjhiddendir"
        hidden_dir.mkdir()
        (hidden_dir / "inside.mp4").write_bytes(b"a video")
        unpack_dir = input_root / "_unpack"
        unpack_dir.mkdir()
        (unpack_dir / "partial.mp4").write_bytes(b"a video")
        proc = run_daemon(SCRIPT, fixture, {})
        assert proc.returncode == 0, proc.stderr
        final_names = sorted(p.name for p in final.iterdir())
        assert final_names == ["jjj-star.webm"], \
            f"only the root-level video must be processed, hidden dirs stay excluded: {final_names}"
        for kept in (
            input_root / ".jjj-hidden.mp4",
            hidden_dir / "inside.mp4",
            unpack_dir / "partial.mp4",
        ):
            assert kept.exists(), f"{kept} must stay excluded and untouched"


def main():
    tests = [
        ("a: file killed N times moved aside/logged, not retried", test_given_up_after_n_failures),
        ("b: stale .inprogress removed on startup, file retried", test_stale_inprogress_lock_removed),
        ("c: OOM kills count as interruptions, bounded", test_oom_backoff_and_bound),
        ("d: duplicate basenames tracked independently, failed dir disambiguates", test_duplicate_basenames_tracked_independently),
        ("e: bound saved on interrupt is enforced, file moved aside without encoding", test_recovery_gives_up_when_bound_already_reached),
        ("f: a failed encode counts one attempt, no interruption", test_attempts_persisted_before_launch),
        ("g: retry delay only after a failed encode that will be retried", test_retry_delay_only_after_a_failed_encode),
        ("h: input root under a dot-prefixed ancestor processed, hidden/_unpack excluded", test_dot_prefixed_input_root_processed),
        ("i: hidden input root with glob chars processed, hidden/_unpack excluded", test_hidden_input_root_with_glob_chars_processed),
        ("j: input root with glob chars does not unhide its subdirs", test_glob_char_input_root_does_not_unhide_subdirs),
        ("k: an OOM kill is not a failed attempt", test_oom_kill_is_not_a_failed_attempt),
        ("l: the unit killed mid-encode is not a failed attempt", test_daemon_killed_mid_encode_is_not_a_failed_attempt),
        ("m: a disk-full failure is not a failed attempt", test_disk_full_failure_is_not_a_failed_attempt),
        ("n: below the memory floor the encode waits", test_memory_floor_defers_encode),
        ("n2: an unreadable memory check does not start an encode", test_unreadable_memory_defers_encode),
        ("o: without disk room the encode waits", test_disk_floor_defers_encode),
    ]
    ok = True
    for desc, fn in tests:
        try:
            fn()
            print(f"  scenario {desc}: pass [OK]")
        except AssertionError as e:
            ok = False
            print(f"  scenario {desc}: FAIL -- {e}")
        except Exception as e:
            ok = False
            print(f"  scenario {desc}: ERROR -- {type(e).__name__}: {e}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
