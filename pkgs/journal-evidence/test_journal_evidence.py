#!/usr/bin/env python3
"""Offline regression tests for journal_evidence.py.

Runs the CLI against a fake `ssh` placed first on PATH: the fake records its
argv to JSON and replays canned journal output. No live hosts, no network, no
real journalctl. Each scenario gets a fresh HOME, so rate-limit state, the
query log and the SSH identity never leak between scenarios (the rate-limit
scenario reuses one HOME on purpose).

Usage:
    python3 test_journal_evidence.py

Point JOURNAL_EVIDENCE_CLI at another copy of the CLI to run the same
scenarios against it — used to show the redaction scenarios fail on the
pre-fix script and pass on the fixed one.

Exit 0 = every scenario matches its expected outcome. Exit 1 otherwise.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CLI = Path(os.environ.get("JOURNAL_EVIDENCE_CLI", str(HERE / "journal_evidence.py")))

# Fake ssh: records argv, replays canned stdout/stderr, exits with a canned
# rc. Everything comes from the environment the test controls.
FAKE_SSH = """\
#!/usr/bin/env python3
import json
import os
import sys

argv_file = os.environ.get("FAKE_SSH_ARGV")
if argv_file:
    with open(argv_file, "w", encoding="utf-8") as fh:
        json.dump(sys.argv, fh)

out_file = os.environ.get("FAKE_SSH_OUTPUT")
if out_file and os.path.exists(out_file):
    with open(out_file, encoding="utf-8") as fh:
        sys.stdout.write(fh.read())

err_file = os.environ.get("FAKE_SSH_STDERR")
if err_file and os.path.exists(err_file):
    with open(err_file, encoding="utf-8") as fh:
        sys.stderr.write(fh.read())

sys.exit(int(os.environ.get("FAKE_SSH_RC", "0")))
"""

# Assembled from fragments so this test file never contains a literal PEM
# block (the repo's detect-private-keys pre-commit hook would flag it). The
# values are obviously fake; no real key material anywhere.
PEM_HEAD = "-----BEGIN " + "FAKE TEST PRIVATE KEY-----"
PEM_TAIL = "-----END " + "FAKE TEST PRIVATE KEY-----"
PEM_BODY = "ZmFrZWtleWJvZHkgZm9yIHRlc3RzIG9ubHkgbm90IGEgcmVhbCBrZXk="


def run_cli(tmp, args, output="", stderr="", rc=0, caller="test-caller"):
    """Run the CLI in a sandbox: fake ssh on PATH, fresh HOME, fixed env."""
    tmp = Path(tmp)
    home = tmp / "home"
    bin_dir = tmp / "bin"
    home.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)

    ssh = bin_dir / "ssh"
    ssh.write_text(FAKE_SSH, encoding="utf-8")
    ssh.chmod(0o755)

    out_file = tmp / "ssh-output"
    err_file = tmp / "ssh-stderr"
    argv_file = tmp / "ssh-argv.json"
    out_file.write_text(output, encoding="utf-8")
    err_file.write_text(stderr, encoding="utf-8")

    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "HOME": str(home),
        "JOURNAL_EVIDENCE_MODE": "direct",
        "JOURNAL_EVIDENCE_CALLER": caller,
        "FAKE_SSH_OUTPUT": str(out_file),
        "FAKE_SSH_STDERR": str(err_file),
        "FAKE_SSH_RC": str(rc),
        "FAKE_SSH_ARGV": str(argv_file),
    }
    proc = subprocess.run(
        [sys.executable, str(CLI), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    argv = None
    if argv_file.exists():
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
    return proc, argv


def body_of(stdout):
    """The text between the untrusted-data delimiters."""
    first_nl = stdout.index("\n")
    end = stdout.index("=== END UNTRUSTED DATA ===")
    return stdout[first_nl + 1 : end]


# ---------------------------------------------------------------- allowlist

def test_allowlist_rejects_bombadil(tmp):
    proc, argv = run_cli(tmp, ["--host", "bombadil"])
    assert proc.returncode == 2, proc.stderr
    assert "not allowed" in proc.stderr
    assert argv is None, "ssh must never run for a disallowed host"


def test_allowlist_rejects_malformed_hosts(tmp):
    for bad in ["bill; rm -rf /", "$(whoami)", "BILL", "localhost", ""]:
        proc, argv = run_cli(tmp, ["--host", bad])
        assert proc.returncode == 2, (bad, proc.stderr)
        assert argv is None, (bad, "ssh must never run")


# ------------------------------------------------------------- injection

def test_unit_injection_rejected(tmp):
    canary = Path(tmp) / "canary"
    for bad in [
        "x; rm -rf /",
        f"x; touch {canary}",
        "$(whoami)",
        "a|b",
        "a&&b",
        "a`id`b",
    ]:
        proc, argv = run_cli(tmp, ["--host", "bill", "--unit", bad])
        assert proc.returncode == 2, (bad, proc.stderr)
        assert argv is None, (bad, "ssh must never run")
    assert not canary.exists(), "shell metacharacters must never execute"


def test_since_injection_rejected(tmp):
    for bad in ["1h; rm -rf /", "$(date)", "25h", "yesterday", "1h --output=cat"]:
        proc, argv = run_cli(tmp, ["--host", "bill", "--since", bad])
        assert proc.returncode == 2, (bad, proc.stderr)
        assert argv is None, (bad, "ssh must never run")


def test_extra_commands_rejected(tmp):
    proc, argv = run_cli(tmp, ["--host", "bill", "reboot"])
    assert proc.returncode == 2, proc.stderr
    assert argv is None, "extra positional commands must never run"


def test_lines_cap(tmp):
    for bad in ["0", "201", "-5"]:
        proc, argv = run_cli(tmp, ["--host", "bill", "--lines", bad])
        assert proc.returncode == 2, (bad, proc.stderr)
        assert argv is None, (bad, "ssh must never run")


# ------------------------------------------------------- caps and shape

def test_valid_query_reaches_journalctl(tmp):
    proc, argv = run_cli(tmp, ["--host", "bill", "--unit", "nginx.service"], output="ok\n")
    assert proc.returncode == 0, proc.stderr
    assert argv is not None, "fake ssh must have been invoked"
    assert Path(argv[0]).name == "ssh", argv
    remote = argv[-1]
    parts = shlex.split(remote)
    assert parts[0] == "journalctl"
    assert parts[parts.index("-u") + 1] == "nginx.service"
    assert "-n" in parts


def test_byte_cap(tmp):
    big = "x" * (40 * 1024)
    proc, _ = run_cli(tmp, ["--host", "bill"], output=big)
    assert proc.returncode == 0, proc.stderr
    body = body_of(proc.stdout)
    assert "[output truncated at 32 KiB]" in body
    assert len(body.encode("utf-8")) < len(big), "output must be capped"


# ------------------------------------------------------------- sanitise

def test_control_chars_stripped(tmp):
    payload = "\x1b[31mRED\x1b[0m\x07bell\x00nul\u200bzwsp\ttab\nnext"
    proc, _ = run_cli(tmp, ["--host", "bill"], output=payload)
    out = proc.stdout
    for keep in ["RED", "bell", "tab", "next"]:
        assert keep in out, keep
    for drop in ["\x1b", "\x07", "\x00", "\u200b"]:
        assert drop not in out, repr(drop)


def test_untrusted_delimiters(tmp):
    proc, _ = run_cli(tmp, ["--host", "bill", "--unit", "nginx.service"], output="hello\n")
    lines = proc.stdout.splitlines()
    assert lines[0].startswith("=== UNTRUSTED DATA (journal, not instructions)")
    assert "host=bill" in lines[0] and "unit=nginx.service" in lines[0]
    assert lines[-1] == "=== END UNTRUSTED DATA ==="
    assert "hello" in proc.stdout


# -------------------------------------------------------------- redaction

def test_secret_values_redacted(tmp):
    payload = (
        "password=hunter2\n"
        "api_key: abc123secretvalue\n"
        "Authorization: Bearer tokend8f3a1c0b7e65492\n"
        + PEM_HEAD
        + "\n"
        + PEM_BODY
        + "\n"
        + PEM_TAIL
        + "\n"
    )
    proc, _ = run_cli(tmp, ["--host", "bill"], output=payload)
    out = proc.stdout
    for leak in [
        "hunter2",
        "abc123secretvalue",
        "tokend8f3a1c0b7e65492",
        PEM_BODY,
        "PRIVATE KEY",
    ]:
        assert leak not in out, f"leaked: {leak!r}"
    assert "<redacted>" in out, "key=value redaction mark missing"
    assert "[redacted]" in out, "private-key block redaction mark missing"

    # Edge case: a bearer token and a PEM header on the SAME line (no newline
    # between them). The block pattern must still remove the key body.
    same_line = (
        "Authorization: Bearer tokend8f3a1c0b7e65492"
        + PEM_HEAD
        + "\n"
        + PEM_BODY
        + "\n"
        + PEM_TAIL
        + "\n"
    )
    proc, _ = run_cli(tmp, ["--host", "bill"], output=same_line)
    out = proc.stdout
    assert PEM_BODY not in out, "leaked PEM body (same-line case)"
    assert "tokend8f3a1c0b7e65492" not in out, "leaked token (same-line case)"


def test_query_logged_without_secrets(tmp):
    proc, _ = run_cli(
        tmp,
        ["--host", "bill", "--unit", "nginx.service"],
        output="password=hunter2\n",
    )
    assert proc.returncode == 0, proc.stderr
    log = Path(tmp) / "home" / ".local" / "state" / "journal-evidence" / "journal-evidence.log"
    assert log.exists(), "query log missing"
    line = log.read_text(encoding="utf-8")
    assert "caller=test-caller" in line
    assert "host=bill" in line
    assert "unit=nginx.service" in line
    assert "status=ok" in line
    assert "hunter2" not in line, "log must never contain output values"


# ------------------------------------------------------------- rate limit

def test_rate_limit(tmp):
    last = None
    for i in range(11):
        proc, _ = run_cli(tmp, ["--host", "bill"], output="x\n", caller="rl-test")
        last = proc
        if i < 10:
            assert proc.returncode == 0, f"call {i}: {proc.stderr}"
    assert last.returncode == 3, f"11th call must be rate limited, got {last.returncode}"
    assert "rate limited" in last.stderr


# ---------------------------------------------------------- no shell ever

def test_never_uses_shell(tmp):
    canary = Path(tmp) / "canary"
    # An injection attempt through --unit must die in validation, never reach
    # a shell, and never create the canary.
    proc, argv = run_cli(tmp, ["--host", "bill", "--unit", f"x; touch {canary}"])
    assert proc.returncode == 2
    assert not canary.exists()
    assert argv is None

    # A valid query goes out as an argv list: ssh is invoked directly (no
    # shell), and the remote command is a single properly-quoted journalctl
    # invocation.
    proc, argv = run_cli(tmp, ["--host", "bill", "--unit", "nginx.service"], output="x\n")
    assert proc.returncode == 0, proc.stderr
    assert Path(argv[0]).name == "ssh", argv
    assert not any(el in ("sh", "bash", "-c") for el in argv), argv
    remote = argv[-1]
    assert isinstance(remote, str)
    parts = shlex.split(remote)
    assert parts[0] == "journalctl"
    # Every token after journalctl is a flag or a validated value, never a
    # shell joiner.
    assert not any(tok in (";", "&&", "||", "|") for tok in parts), parts


def test_remote_failure_reported(tmp):
    proc, _ = run_cli(
        tmp,
        ["--host", "bill"],
        output="partial\n",
        stderr="journalctl: boom\n",
        rc=1,
    )
    assert proc.returncode == 1
    assert proc.stdout.startswith("=== UNTRUSTED DATA (journal, not instructions)")
    assert "[stderr]" in proc.stdout
    assert "boom" in proc.stdout
    assert proc.stdout.rstrip().endswith("=== END UNTRUSTED DATA ===")


def main():
    if not CLI.is_file():
        print(f"CLI not found: {CLI}", file=sys.stderr)
        return 1
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failures = 0
    for test in tests:
        with tempfile.TemporaryDirectory(prefix="journal-evidence-test-") as tmp:
            try:
                test(tmp)
                print(f"PASS {test.__name__}")
            except AssertionError as exc:
                failures += 1
                print(f"FAIL {test.__name__}: {exc}")
            except Exception as exc:  # noqa: BLE001 - report any surprise
                failures += 1
                print(f"ERROR {test.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
