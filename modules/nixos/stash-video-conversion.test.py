#!/usr/bin/env python3
"""Regression test for the stash video convert service logic.

Runs the standalone convert script (modules/nixos/stash-video-convert.sh)
against a fixture state directory per scenario, with fake ffprobe/HandBrakeCLI
on PATH.

Usage:
    python3 stash-video-conversion.test.py

By default the test runs only against the current script, which needs only the
current sources (no git history). The historical comparison against the
pre-fix logic (pinned in PRE_FIX_COMMIT) is opt-in and requires the pinned
commit to be available, e.g. in a full clone or a fetched checkout:

    INCLUDE_OLD=1 python3 stash-video-conversion.test.py

Exit 0 = every scenario matches its expected outcome. Exit 1 otherwise.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
NEW_SCRIPT = REPO / "modules" / "nixos" / "stash-video-convert.sh"
# Last commit before the fix (parent of db80254). Pinned so the historical
# comparison keeps working after the fix merges and origin/main is no longer
# the pre-fix code. Only used by the opt-in historical comparison.
PRE_FIX_COMMIT = "24154cb"


def old_script(tmp_dir: Path) -> Path:
    """Extract the convert script from PRE_FIX_COMMIT (the pre-fix inline logic)
    and write it as a standalone bash file, substituting the Nix interpolations
    with the environment variables the test already sets."""
    nix_text = subprocess.check_output(
        ["git", "-C", str(REPO), "show", f"{PRE_FIX_COMMIT}:modules/nixos/stash-video-conversion.nix"],
        text=True,
    )
    i = nix_text.index("convertScript = pkgs.writeShellScript")
    start = nix_text.index("''", i) + 2
    end = nix_text.index("'';", start)
    body = nix_text[start:end]
    # In a Nix '' string, '' is only a delimiter-toggle that masks
    # interpolation; this shell script contains no literal quotes, so it vanishes.
    body = body.replace("''", "")
    body = body.replace("${cfg.stateDirectory}", "$STATE_DIR")
    body = body.replace("${cfg.incomingDir}", "$INCOMING_DIR")
    body = body.replace("${cfg.transcodingDir}", "$TRANSCODING_DIR")
    body = body.replace("${cfg.finishedDir}", "$FINISHED_DIR")
    body = body.replace("${originsDir}", "$ORIGINS_DIR")
    body = body.replace("${cfg.handbrakePresetJsonFilePath}", "$PRESET_FILE")
    body = body.replace("${cfg.handbrakePreset}", "$PRESET_NAME")
    body = body.replace("${pkgs.ffmpeg}/bin/ffprobe", "ffprobe")
    body = body.replace("${pkgs.handbrake}/bin/HandBrakeCLI", "HandBrakeCLI")
    out = tmp_dir / "stash-video-convert-old.sh"
    out.write_text("#!/usr/bin/env bash\n" + body)
    return out

FAKE_BASH = shutil.which("bash") or "/bin/sh"
FAKE_FFPROBE_TEMPLATE = r"""#!__BASH__
# Fake ffprobe: exits non-zero when the last argument's basename is in
# FAKE_FAIL_PROBE; otherwise prints one subtitle line for *-subs.* files.
for arg in "$@"; do last="$arg"; done
base=$(basename "$last")
IFS=',' read -ra bad <<< "${FAKE_FAIL_PROBE:-}"
for b in "${bad[@]}"; do
  [[ "$b" == "$base" ]] && { echo "[fake ffprobe] $base unreadable" >&2; exit 1; }
done
[[ "$base" == *-subs.* ]] && echo "0"
exit 0
"""

FAKE_HANDBRAKE_TEMPLATE = r"""#!__BASH__
# Fake HandBrakeCLI: exits non-zero when the -i basename is in FAKE_FAIL_ENCODE;
# exits 137 when it is in FAKE_OOM_KILL; SIGKILLs its parent (the convert
# script) when it is in FAKE_KILL_DAEMON, as the OOM killer stopping the whole
# unit does; otherwise creates the -o output.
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


def make_fixture(root: Path, scenario: str) -> dict:
    state = root / "state"
    incoming = root / "incoming"
    transcoding = root / "transcoding"
    finished = root / "finished"
    origins = root / "origins"
    side_dir = state / "incoming-ids"
    pending = state / "pending"
    quarantine = state / "quarantine"
    for d in (incoming, transcoding, finished, origins, side_dir, pending, quarantine,
              state / "failed", state / "attempts"):
        d.mkdir(parents=True)
    (state / "completed.ids").touch()
    (state / "failed.ids").touch()
    (state / "preset.json").touch()

    def add(filename, video_id=None, origin_path=None):
        (incoming / filename).write_bytes(b"source video for " + filename.encode())
        if video_id is not None:
            # Sidecar written by fetch, before the download starts: line 1 is the
            # scene ID, line 2 is the original's remote path.
            sidecar = state / "incoming-ids" / filename
            sidecar.write_text(f"{video_id}\n{origin_path or '/remote/lib/' + filename}\n")

    if scenario.startswith("a"):
        # Leftover A (fails) + new B (succeeds); current-video-id = B's id.
        add("aaa-lefover.mp4", "100", "/remote/lib/aaa-lefover.mp4")
        add("bbb-new.mp4", "200", "/remote/lib/bbb-new.mp4")
        (state / "current-video-id").write_text("200\n")
    elif scenario.startswith("b"):
        add("aaa-ok.mp4", "300", "/remote/lib/aaa-ok.mp4")
        add("bbb-ok.mp4", "400", "/remote/lib/bbb-ok.mp4")
        (state / "current-video-id").write_text("400\n")
    elif scenario.startswith("c"):
        # Leftover A fails ffprobe; B must still complete.
        add("aaa-badprobe.mp4", "500", "/remote/lib/aaa-badprobe.mp4")
        add("bbb-good.mp4", "600", "/remote/lib/bbb-good.mp4")
        (state / "current-video-id").write_text("600\n")
    elif scenario.startswith("d"):
        # Single-file legacy: no sidecars, current-video-id set.
        add("ccc-single.mp4")
        (state / "current-video-id").write_text("1100\n")
    elif scenario.startswith("e"):
        # Multiple incoming files, no sidecars: quarantined, never guessed.
        add("aaa-ambiguous.mp4")
        add("bbb-ambiguous.mp4")
        (state / "current-video-id").write_text("1200\n")
    elif scenario.startswith("f"):
        # Subtitle-bearing source -> MKV output.
        add("aaa-subs.mkv", "1300", "/remote/lib/aaa-subs.mkv")
        (state / "current-video-id").write_text("1300\n")
    elif scenario.startswith("h"):
        # OOM-killed encode: file must be kept for a later retry.
        add("aaa-oom.mp4", "800", "/remote/lib/aaa-oom.mp4")
    elif scenario.startswith("j"):
        add("aaa-oom.mp4", "800", "/remote/lib/aaa-oom.mp4")
    elif scenario.startswith("k"):
        add("aaa-flaky.mp4", "940", "/remote/lib/aaa-flaky.mp4")
    elif scenario.startswith("l"):
        add("aaa-oom1.mp4", "950", "/remote/lib/aaa-oom1.mp4")
    elif scenario.startswith("m"):
        add("aaa-unitkill.mp4", "960", "/remote/lib/aaa-unitkill.mp4")
    elif scenario.startswith("n"):
        add("aaa-full.mp4", "970", "/remote/lib/aaa-full.mp4")
    elif scenario.startswith("o"):
        add("aaa-mem.mp4", "980", "/remote/lib/aaa-mem.mp4")
    elif scenario.startswith("p"):
        add("aaa-disk.mp4", "990", "/remote/lib/aaa-disk.mp4")
    elif scenario.startswith("i"):
        # Shared-lock contention: some other pipeline holds it.
        add("aaa-locked.mp4", "900", "/remote/lib/aaa-locked.mp4")
    elif scenario.startswith("g"):
        # Interrupted encode: pending record + finished file + sidecar present.
        add("bbb-recovered.mp4", "700", "/remote/lib/bbb-recovered.mp4")
        (finished / "700.webm").write_bytes(b"converted data for bbb-recovered.mp4\n")
        (pending / "bbb-recovered.mp4").write_text("700\n/remote/lib/bbb-recovered.mp4\n")
    else:
        raise ValueError(scenario)

    return {
        "root": root, "state": state, "incoming": incoming,
        "transcoding": transcoding, "finished": finished,
        "origins": origins, "side_dir": side_dir, "pending": pending,
        "quarantine": quarantine,
        "completed": state / "completed.ids", "failed": state / "failed.ids",
        "failed_dir": state / "failed", "attempts_dir": state / "attempts",
    }


def make_fake_bin(root: Path) -> Path:
    fake_bin = root / "fakebin"
    fake_bin.mkdir(exist_ok=True)
    (fake_bin / "ffprobe").write_text(FAKE_FFPROBE_TEMPLATE.replace("__BASH__", FAKE_BASH))
    (fake_bin / "ffprobe").chmod(0o755)
    (fake_bin / "HandBrakeCLI").write_text(FAKE_HANDBRAKE_TEMPLATE.replace("__BASH__", FAKE_BASH))
    (fake_bin / "HandBrakeCLI").chmod(0o755)
    (fake_bin / "df").write_text(FAKE_DF_TEMPLATE.replace("__BASH__", FAKE_BASH))
    (fake_bin / "df").chmod(0o755)
    return fake_bin


def run_script(script: Path, fixture: dict, extra_env: dict):
    env = dict(os.environ)
    env["PATH"] = f"{make_fake_bin(fixture['root'])}:{os.environ['PATH']}"
    env["STATE_DIR"] = str(fixture["state"])
    env["INCOMING_DIR"] = str(fixture["incoming"])
    env["TRANSCODING_DIR"] = str(fixture["transcoding"])
    env["FINISHED_DIR"] = str(fixture["finished"])
    env["ORIGINS_DIR"] = str(fixture["origins"])
    env["PRESET_FILE"] = str(fixture["state"] / "preset.json")
    env["PRESET_NAME"] = "TestPreset"
    env.update(extra_env)
    return subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, timeout=60,
    )


def read_ids(path: Path):
    if not path.exists():
        return []
    return [line.strip() for line in path.read_text().splitlines() if line.strip()]


def finished_names(fixture):
    return [f.name for f in fixture["finished"].glob("*")]


def finished_origin_ids(fixture):
    return [f.name for f in (fixture["origins"] / "finished").glob("*")] if (fixture["origins"] / "finished").exists() else []


# ---------------------------------------------------------------- scenarios

def scenario_a(fixture, script):
    # One failed attempt against the default bound (3) would keep the file for a
    # retry; pin MAX_ATTEMPTS=1 so this scenario keeps its legacy single-attempt shape.
    proc = run_script(script, fixture, {"FAKE_FAIL_ENCODE": "aaa-lefover.mp4", "MAX_ATTEMPTS": "1"})
    assert proc.returncode == 0, f"script exited {proc.returncode}: {proc.stderr}"
    completed, failed = read_ids(fixture["completed"]), read_ids(fixture["failed"])
    assert "200" in completed, f"B's id never recorded (got {completed}); fetch would skip it"
    assert "100" in failed, f"A's id never recorded as failed (got {failed})"
    assert "100" not in completed
    finished = finished_names(fixture)
    assert any(n.startswith("200.") for n in finished), f"B missing from finished: {finished}"
    assert not list(fixture["incoming"].glob("aaa-lefover.mp4")), "failed source must not be left behind"
    assert list(fixture["failed_dir"].glob("aaa-lefover.mp4")), "failed source must have been moved aside"
    assert "200" in finished_origin_ids(fixture), "finished origin record for B missing"


def scenario_b(fixture, script):
    proc = run_script(script, fixture, {})
    assert proc.returncode == 0, proc.stderr
    completed = read_ids(fixture["completed"])
    assert "300" in completed and "400" in completed, f"both must be completed (got {completed})"
    finished = finished_names(fixture)
    assert any(n.startswith("300.") for n in finished), finished
    assert any(n.startswith("400.") for n in finished), finished


def scenario_c(fixture, script):
    proc = run_script(script, fixture, {"FAKE_FAIL_PROBE": "aaa-badprobe.mp4"})
    completed, failed = read_ids(fixture["completed"]), read_ids(fixture["failed"])
    assert "600" in completed, f"B blocked by A's ffprobe failure (completed: {completed})"
    assert "500" in failed, f"A not marked failed (failed: {failed})"
    finished = finished_names(fixture)
    assert any(n.startswith("600.") for n in finished), f"B missing from finished: {finished}"


def scenario_d(fixture, script):
    proc = run_script(script, fixture, {})
    assert proc.returncode == 0, proc.stderr
    completed = read_ids(fixture["completed"])
    assert "1100" in completed, f"legacy single-file ID not recorded (got {completed})"
    assert not (fixture["state"] / "current-video-id").exists(), "current-video-id not cleared"


def scenario_e(fixture, script):
    proc = run_script(script, fixture, {})
    completed, failed = read_ids(fixture["completed"]), read_ids(fixture["failed"])
    assert not completed and not failed, f"IDs must not be invented (completed: {completed}, failed: {failed})"
    q = [f for f in fixture["quarantine"].glob("*")]
    assert len(q) == 2, f"ambiguous files must be quarantined: {q}"
    assert not (fixture["state"] / "current-video-id").exists(), "stale marker must be retired"
    for d in q:
        files = [f for f in d.glob("*") if f.is_file()]
        assert len(files) == 1, f"missing quarantined input in {d}"


def scenario_f(fixture, script):
    proc = run_script(script, fixture, {})
    assert proc.returncode == 0, proc.stderr
    completed = read_ids(fixture["completed"])
    assert "1300" in completed, f"subtitle-bearing file not completed (got {completed})"
    finished = finished_names(fixture)
    assert any(n.endswith(".av1.mkv") for n in finished), f"expected MKV output: {finished}"


def scenario_g(fixture, script):
    # An interrupted encode is fully recorded before anything else runs:
    # origin record + completed ID in the finished ledger, pending record and
    # sidecar gone, and the finished output kept for the upload stage.
    proc = run_script(script, fixture, {})
    assert proc.returncode == 0, proc.stderr
    completed, failed = read_ids(fixture["completed"]), read_ids(fixture["failed"])
    assert "700" in completed, f"interrupted encode never recorded (completed: {completed}, failed: {failed})"
    assert not list(fixture["pending"].glob("*")), "pending record survived"
    assert not list(fixture["side_dir"].glob("*")), "sidecar survived"
    finished = finished_names(fixture)
    assert "700.webm" in finished, f"finished output missing: {finished}"
    origin_records = finished_origin_ids(fixture)
    assert "700" in origin_records, f"finished origin record missing: {origin_records}"
    assert (fixture["origins"] / "finished" / "700").read_text().strip() == "/remote/lib/bbb-recovered.mp4"


def scenario_h(fixture, script):
    proc = run_script(script, fixture, {"FAKE_OOM_KILL": "aaa-oom.mp4"})
    assert proc.returncode == 0, f"script exited {proc.returncode}: {proc.stderr}"
    completed, failed = read_ids(fixture["completed"]), read_ids(fixture["failed"])
    assert "800" not in completed and "800" not in failed, f"OOM-killed file must neither complete nor fail (completed: {completed}, failed: {failed})"
    assert list(fixture["incoming"].glob("aaa-oom.mp4")), "OOM-killed input must be kept for retry"
    assert list(fixture["side_dir"].glob("aaa-oom.mp4")), "sidecar must be kept for retry"
    assert not finished_names(fixture), f"no output expected on OOM kill: {finished_names(fixture)}"


def scenario_i(fixture, script):
    # Shared-lock contention is a normal skip-this-cycle outcome, not an
    # error: exit 0 with the empty-incoming flag set (so the upload service
    # does not loop back into fetch), nothing touched, nothing recorded, and
    # the output mentions the lock.
    import fcntl
    lock_path = fixture["root"] / "shared.lock"
    lock_path.touch(mode=0o666)
    fd = open(lock_path, "w")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        proc = run_script(script, fixture, {"SHARED_LOCK_PATH": str(lock_path)})
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        fd.close()
    assert proc.returncode == 0, f"busy shared lock must be a successful skip, not an error (exit {proc.returncode}: {proc.stderr})"
    assert (fixture["state"] / "empty-incoming-flag").exists(), "the skip must set the empty-incoming flag so upload does not loop back into fetch"
    completed, failed = read_ids(fixture["completed"]), read_ids(fixture["failed"])
    assert "900" not in completed and "900" not in failed, f"nothing may be recorded under lock contention (completed: {completed}, failed: {failed})"
    assert list(fixture["incoming"].glob("aaa-locked.mp4")), "input must survive lock contention, untouched in incoming/"
    assert "shared lock" in proc.stdout + proc.stderr, f"output must mention the lock (stdout: {proc.stdout!r}, stderr: {proc.stderr!r})"


def scenario_j(fixture, script):
    # OOM-killed encode: an interruption, kept for retry until the
    # interruption bound, then moved aside.
    env = {"FAKE_OOM_KILL": "aaa-oom.mp4", "MAX_INTERRUPTIONS": "3"}
    for i in range(1, 4):
        proc = run_script(script, fixture, env)
        assert proc.returncode == 0, f"attempt {i}: {proc.stderr}"
        if i < 3:
            assert list(fixture["incoming"].glob("aaa-oom.mp4")), f"attempt {i}: file must be kept for a retry"
            assert not read_ids(fixture["failed"]), f"attempt {i}: must not be recorded as failed yet"
        else:
            assert not list(fixture["incoming"].glob("aaa-oom.mp4")), "attempt 3: file must have been moved aside"
    assert not list(fixture["side_dir"].glob("aaa-oom.mp4")), "sidecar must move aside too"
    assert "800" in read_ids(fixture["failed"]), "OOM-bound file must be recorded as failed"
    assert list(fixture["failed_dir"].glob("aaa-oom.mp4")), "OOM-bound file must be in failed/"
    sidecar_dest = list((fixture["failed_dir"] / "metadata").glob("aaa-oom.mp4"))
    assert sidecar_dest, "sidecar must be preserved in failed/metadata/ without clobbering the video"
    assert sidecar_dest[0].read_text().splitlines()[0] == "800", "sidecar content must be unchanged"
    assert not (fixture["attempts_dir"] / "800").exists(), "counter must be removed on give-up"
    assert not (fixture["attempts_dir"] / "800.interrupts").exists(), "interruption counter must be removed on give-up"


def scenario_k(fixture, script):
    # Non-OOM encode failure: kept for retry until the attempt bound, then moved aside.
    env = {"FAKE_FAIL_ENCODE": "aaa-flaky.mp4", "MAX_ATTEMPTS": "3"}
    for i in range(1, 4):
        proc = run_script(script, fixture, env)
        assert proc.returncode == 0, f"attempt {i}: {proc.stderr}"
        if i < 3:
            assert list(fixture["incoming"].glob("aaa-flaky.mp4")), f"attempt {i}: file must be kept for a retry"
            assert not read_ids(fixture["failed"]), f"attempt {i}: must not be recorded as failed yet"
            # The kept file waits for the launcher timer: the empty flag ends
            # this convert -> upload -> fetch cycle.
            assert (fixture["state"] / "empty-incoming-flag").exists(), f"attempt {i}: retry must be deferred"
        else:
            assert not list(fixture["incoming"].glob("aaa-flaky.mp4")), "attempt 3: file must have been moved aside"
            assert not (fixture["state"] / "empty-incoming-flag").exists(), "a given-up file must not stop the cycle"
    assert "940" in read_ids(fixture["failed"]), "non-OOM-bound file must be recorded as failed"
    assert list(fixture["failed_dir"].glob("aaa-flaky.mp4")), "non-OOM-bound file must be in failed/"
    sidecar_dest = list((fixture["failed_dir"] / "metadata").glob("aaa-flaky.mp4"))
    assert sidecar_dest, "sidecar must be preserved in failed/metadata/ without clobbering the video"
    assert not (fixture["attempts_dir"] / "940").exists(), "counter must be removed on give-up"


def count(path: Path) -> int:
    return int(path.read_text().strip()) if path.exists() else 0


def scenario_l(fixture, script):
    # An OOM kill does not use up a failed attempt: with MAX_ATTEMPTS=1 the
    # file is kept for a retry, not moved aside.
    proc = run_script(script, fixture, {"FAKE_OOM_KILL": "aaa-oom1.mp4", "MAX_ATTEMPTS": "1"})
    assert proc.returncode == 0, proc.stderr
    assert list(fixture["incoming"].glob("aaa-oom1.mp4")), "an OOM kill must keep the file for retry"
    assert "950" not in read_ids(fixture["failed"]), "an OOM kill must not mark the file failed"
    assert count(fixture["attempts_dir"] / "950") == 0, "an OOM kill is not a failed attempt"
    assert count(fixture["attempts_dir"] / "950.interrupts") == 1, "an OOM kill is an interruption"


def scenario_m(fixture, script):
    # The OOM killer stopping the whole unit mid-encode leaves an
    # interruption, not a failed attempt; the next run converts the file.
    proc = run_script(script, fixture, {"FAKE_KILL_DAEMON": "aaa-unitkill.mp4", "MAX_ATTEMPTS": "1"})
    assert proc.returncode == -9, f"the fake must have SIGKILLed the script: {proc.returncode}"
    assert count(fixture["attempts_dir"] / "960") == 0, "a killed unit is not a failed attempt"
    assert count(fixture["attempts_dir"] / "960.interrupts") == 1, "a killed unit is an interruption"
    proc = run_script(script, fixture, {"MAX_ATTEMPTS": "1"})
    assert proc.returncode == 0, proc.stderr
    assert "960" in read_ids(fixture["completed"]), "the next run must convert the file"
    assert not (fixture["attempts_dir"] / "960.interrupts").exists()


def scenario_n(fixture, script):
    # An encode that fails with the disk full is an interruption, not a
    # failed attempt.
    env = {"FAKE_FAIL_ENCODE": "aaa-full.mp4", "FAKE_DF_AVAIL": "1000", "MAX_ATTEMPTS": "1"}
    proc = run_script(script, fixture, env)
    assert proc.returncode == 0, proc.stderr
    assert list(fixture["incoming"].glob("aaa-full.mp4")), "a full disk must keep the file for retry"
    assert "970" not in read_ids(fixture["failed"]), "a full disk must not mark the file failed"
    assert count(fixture["attempts_dir"] / "970") == 0, "a full disk is not a failed attempt"
    assert "disk full" in proc.stderr, proc.stderr


def scenario_o(fixture, script):
    # Below MIN_AVAILABLE_MEM_GB the encode is not started, nothing is
    # counted, and the cycle ends (empty flag); with enough memory it runs.
    meminfo = fixture["root"] / "meminfo"
    meminfo.write_text("MemTotal: 65000000 kB\nMemAvailable: 8000000 kB\n")
    env = {"MIN_AVAILABLE_MEM_GB": "24", "MEMINFO_FILE": str(meminfo)}
    proc = run_script(script, fixture, env)
    assert proc.returncode == 0, proc.stderr
    assert "Not starting" in proc.stdout and "available memory" in proc.stdout, proc.stdout
    assert (fixture["state"] / "empty-incoming-flag").exists(), "a shortage must end the cycle"
    assert list(fixture["incoming"].glob("aaa-mem.mp4")), "input must be kept"
    assert not (fixture["attempts_dir"] / "980").exists() and not (fixture["attempts_dir"] / "980.interrupts").exists()
    meminfo.write_text("MemTotal: 65000000 kB\nMemAvailable: 40000000 kB\n")
    proc = run_script(script, fixture, env)
    assert proc.returncode == 0, proc.stderr
    assert "980" in read_ids(fixture["completed"]), "must convert once memory is available"


def scenario_p(fixture, script):
    # Without room for the input's size plus MIN_FREE_DISK_GB the encode is
    # not started and nothing is counted.
    env = {"MIN_FREE_DISK_GB": "20", "FAKE_DF_AVAIL": str(10 * 1024**3)}
    proc = run_script(script, fixture, env)
    assert proc.returncode == 0, proc.stderr
    assert "Not starting" in proc.stdout and "free disk" in proc.stdout, proc.stdout
    assert (fixture["state"] / "empty-incoming-flag").exists(), "a shortage must end the cycle"
    assert not (fixture["attempts_dir"] / "990.interrupts").exists()
    env["FAKE_DF_AVAIL"] = str(30 * 1024**3)
    proc = run_script(script, fixture, env)
    assert "990" in read_ids(fixture["completed"]), "must convert once there is room"


SCENARIOS = [
    ("a", scenario_a, "leftover A fails + new B succeeds: A failed, B completed, B not skipped"),
    ("b", scenario_b, "both files succeed: both completed"),
    ("c", scenario_c, "ffprobe failure on A does not block B"),
    ("d", scenario_d, "single-file legacy behavior"),
    ("e", scenario_e, "ambiguous multi-file quarantined, never guessed"),
    ("f", scenario_f, "subtitle-bearing file keeps .av1.mkv output"),
    ("g", scenario_g, "interrupted encode is recorded before upload can consume it"),
    ("h", scenario_h, "OOM-killed encode is kept for retry, never failed"),
    ("i", scenario_i, "shared-lock contention is a successful skip: exit 0 + empty flag, nothing touched or recorded"),
    ("j", scenario_j, "OOM-killed encode kept for retry until the interruption bound, then moved aside"),
    ("k", scenario_k, "non-OOM encode failure kept for retry until the attempt bound, then moved aside"),
    ("l", scenario_l, "an OOM kill is not a failed attempt"),
    ("m", scenario_m, "the unit killed mid-encode is not a failed attempt"),
    ("n", scenario_n, "a disk-full failure is not a failed attempt"),
    ("o", scenario_o, "below the memory floor the cycle ends, nothing counted"),
    ("p", scenario_p, "without disk room the cycle ends, nothing counted"),
]

EXPECTED = {name: "pass" for name, _, _ in SCENARIOS}
# Old (pre-fix 24154cb) inline logic: per-file ID gaps, hard-abort on ffprobe
# failure, shared current-video-id - these must all FAIL.
EXPECTED_OLD = {"a": "fail", "b": "fail", "c": "fail", "d": "pass", "e": "fail", "f": "pass", "g": "fail", "h": "fail", "i": "fail", "j": "fail", "k": "fail", "l": "fail", "m": "fail", "n": "fail", "o": "fail", "p": "fail"}


def run_all(script, expected):
    results = {}
    for name, fn, desc in SCENARIOS:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fixture = make_fixture(root, name)
            try:
                fn(fixture, script)
                results[name] = ("pass", "")
            except AssertionError as e:
                results[name] = ("fail", str(e).splitlines()[0] if str(e) else repr(e))
            except Exception as e:
                results[name] = ("fail", f"{type(e).__name__}: {e}")
    return results


def report(label, results, expected):
    ok = True
    print(f"  -- {label}")
    for name, _fn, desc in SCENARIOS:
        status, err = results[name]
        want = expected[name]
        verdict = "OK" if status == want else "MISMATCH"
        if status != want:
            ok = False
        print(f"    scenario {name} ({desc}): {status} (expected {want}) [{verdict}]{f' -- {err}' if err else ''}")
    return ok


def main():
    new_ok = report("new script", run_all(NEW_SCRIPT, EXPECTED), EXPECTED)
    # Historical comparison: needs the pinned pre-fix commit
    # (PRE_FIX_COMMIT) to be available in this checkout. Opt-in; skipped by
    # default so the regression run needs only the current sources.
    old_ok = True
    if os.environ.get("INCLUDE_OLD", "") == "1":
        with tempfile.TemporaryDirectory() as td:
            try:
                old_script_path = old_script(Path(td))
            except Exception as e:
                print(f"  -- old script (pre-fix {PRE_FIX_COMMIT}): unavailable ({type(e).__name__}: {e})")
                print("    historical comparison cannot run here; the default run above is the verdict")
                return 0 if new_ok else 1
            old_ok = report(
                f"old script (pre-fix {PRE_FIX_COMMIT}, expected to fail the per-file scenarios)",
                run_all(old_script_path, EXPECTED_OLD),
                EXPECTED_OLD,
            )
    return 0 if (new_ok and old_ok) else 1


if __name__ == "__main__":
    sys.exit(main())
