#!/usr/bin/env python3
"""Regression test for the stash video convert service logic.

Runs the standalone convert script (modules/nixos/stash-video-convert.sh)
against a fixture state directory per scenario, with fake ffprobe/HandBrakeCLI
on PATH.

Usage:
    python3 stash-video-conversion.test.py

Exit 0 = all scenarios pass. Exit 1 otherwise.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
NEW_SCRIPT = REPO / "modules" / "nixos" / "stash-video-convert.sh"
# Last commit before the fix (parent of db80254). Pinned so the test keeps
# extracting the pre-fix inline logic after the fix merges and origin/main is
# no longer the pre-fix code.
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
# otherwise creates the -o output.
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
mkdir -p "$(dirname "$OUTPUT")"
printf 'converted data for %s\n' "$base" > "$OUTPUT"
exit 0
"""


def make_fixture(root: Path, scenario: str) -> dict:
    state = root / "state"
    incoming = root / "incoming"
    transcoding = root / "transcoding"
    finished = root / "finished"
    origins = root / "origins"
    side_dir = state / "incoming-ids"
    quarantine = state / "quarantine"
    for d in (incoming, transcoding, finished, origins, side_dir, quarantine):
        d.mkdir(parents=True)
    (state / "completed.ids").touch()
    (state / "failed.ids").touch()
    (state / "preset.json").touch()

    def add(filename, sidecar=None):
        (incoming / filename).write_bytes(b"source video for " + filename.encode())
        if sidecar is not None:
            (side_dir / filename).write_text(sidecar + "\n")

    def origin(filename, remote_path):
        (origins / filename).write_text(remote_path + "\n")

    if scenario.startswith("a"):
        # Leftover A (fails) + new B (succeeds); current-video-id = B's id.
        add("aaa-lefover.mp4", "100")
        add("bbb-new.mp4", "200")
        (state / "current-video-id").write_text("200\n")
        origin("aaa-lefover.mp4", "/remote/lib/aaa-lefover.mp4")
        origin("bbb-new.mp4", "/remote/lib/bbb-new.mp4")
    elif scenario.startswith("b"):
        add("aaa-ok.mp4", "300")
        add("bbb-ok.mp4", "400")
        (state / "current-video-id").write_text("400\n")
        origin("aaa-ok.mp4", "/remote/lib/aaa-ok.mp4")
        origin("bbb-ok.mp4", "/remote/lib/bbb-ok.mp4")
    elif scenario.startswith("c"):
        # Leftover A fails ffprobe; B must still complete.
        add("aaa-badprobe.mp4", "500")
        add("bbb-good.mp4", "600")
        (state / "current-video-id").write_text("600\n")
        origin("aaa-badprobe.mp4", "/remote/lib/aaa-badprobe.mp4")
        origin("bbb-good.mp4", "/remote/lib/bbb-good.mp4")
    elif scenario.startswith("d"):
        # Single-file legacy: no sidecars, current-video-id set.
        add("ccc-single.mp4")
        (state / "current-video-id").write_text("1100\n")
        origin("ccc-single.mp4", "/remote/lib/ccc-single.mp4")
    elif scenario.startswith("e"):
        # Multiple incoming files, no sidecars: quarantined, never guessed.
        add("aaa-ambiguous.mp4")
        add("bbb-ambiguous.mp4")
        (state / "current-video-id").write_text("1200\n")
        origin("aaa-ambiguous.mp4", "/remote/lib/aaa-ambiguous.mp4")
        origin("bbb-ambiguous.mp4", "/remote/lib/bbb-ambiguous.mp4")
    elif scenario.startswith("f"):
        # Subtitle-bearing source -> MKV output.
        add("aaa-subs.mkv", "1300")
        (state / "current-video-id").write_text("1300\n")
        origin("aaa-subs.mkv", "/remote/lib/aaa-subs.mkv")
    else:
        raise ValueError(scenario)

    return {
        "root": root, "state": state, "incoming": incoming,
        "transcoding": transcoding, "finished": finished,
        "origins": origins, "side_dir": side_dir, "quarantine": quarantine,
        "completed": state / "completed.ids", "failed": state / "failed.ids",
    }


def make_fake_bin(root: Path) -> Path:
    fake_bin = root / "fakebin"
    fake_bin.mkdir(exist_ok=True)
    (fake_bin / "ffprobe").write_text(FAKE_FFPROBE_TEMPLATE.replace("__BASH__", FAKE_BASH))
    (fake_bin / "ffprobe").chmod(0o755)
    (fake_bin / "HandBrakeCLI").write_text(FAKE_HANDBRAKE_TEMPLATE.replace("__BASH__", FAKE_BASH))
    (fake_bin / "HandBrakeCLI").chmod(0o755)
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


# ---------------------------------------------------------------- scenarios

def scenario_a(fixture, script):
    proc = run_script(script, fixture, {"FAKE_FAIL_ENCODE": "aaa-lefover.mp4"})
    assert proc.returncode == 0, f"script exited {proc.returncode}: {proc.stderr}"
    completed, failed = read_ids(fixture["completed"]), read_ids(fixture["failed"])
    assert "200" in completed, f"B's id never recorded (got {completed}); fetch would skip it"
    assert "100" in failed, f"A's id never recorded as failed (got {failed})"
    assert "100" not in completed
    finished = finished_names(fixture)
    assert any(n.startswith("bbb-new") for n in finished), f"B missing from finished: {finished}"
    assert not list(fixture["incoming"].glob("aaa-lefover.mp4")), "failed source must not be left behind"


def scenario_b(fixture, script):
    proc = run_script(script, fixture, {})
    assert proc.returncode == 0, proc.stderr
    completed = read_ids(fixture["completed"])
    assert "300" in completed and "400" in completed, f"both must be completed (got {completed})"
    finished = finished_names(fixture)
    assert any(n.startswith("aaa-ok") for n in finished), finished
    assert any(n.startswith("bbb-ok") for n in finished), finished


def scenario_c(fixture, script):
    proc = run_script(script, fixture, {"FAKE_FAIL_PROBE": "aaa-badprobe.mp4"})
    completed, failed = read_ids(fixture["completed"]), read_ids(fixture["failed"])
    assert "600" in completed, f"B blocked by A's ffprobe failure (completed: {completed})"
    assert "500" in failed, f"A not marked failed (failed: {failed})"
    finished = finished_names(fixture)
    assert any(n.startswith("bbb-good") for n in finished), f"B missing from finished: {finished}"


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


def scenario_f(fixture, script):
    proc = run_script(script, fixture, {})
    assert proc.returncode == 0, proc.stderr
    completed = read_ids(fixture["completed"])
    assert "1300" in completed, f"subtitle-bearing file not completed (got {completed})"
    finished = finished_names(fixture)
    assert any(n.endswith(".av1.mkv") for n in finished), f"expected MKV output: {finished}"


SCENARIOS = [
    ("a", scenario_a, "leftover A fails + new B succeeds: A failed, B completed, B not skipped"),
    ("b", scenario_b, "both files succeed: both completed"),
    ("c", scenario_c, "ffprobe failure on A does not block B"),
    ("d", scenario_d, "single-file legacy behavior"),
    ("e", scenario_e, "ambiguous multi-file quarantined, never guessed"),
    ("f", scenario_f, "subtitle-bearing file keeps .av1.mkv output"),
]

EXPECTED = {name: "pass" for name, _, _ in SCENARIOS}
# Old (pre-fix 24154cb) inline logic: per-file ID gaps, hard-abort on ffprobe
# failure, shared current-video-id - these must all FAIL.
EXPECTED_OLD = {"a": "fail", "b": "fail", "c": "fail", "d": "pass", "e": "fail", "f": "pass"}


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
    with tempfile.TemporaryDirectory() as td:
        old_ok = report(
            "old script (pre-fix 24154cb, expected to fail the per-file scenarios)",
            run_all(old_script(Path(td)), EXPECTED_OLD),
            EXPECTED_OLD,
        )
    return 0 if (new_ok and old_ok) else 1


if __name__ == "__main__":
    sys.exit(main())
