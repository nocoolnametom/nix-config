#!/usr/bin/env python3
"""journal-evidence — read-only journal query CLI for the agent-worker.

Runs a journalctl query against whitelisted hosts (bill, smeagol) and prints
the output wrapped in explicit UNTRUSTED DATA delimiters. Never returns or
executes a shell, never writes anything.

Two invocation modes:
  direct  — the caller is the agent-worker on barliman; ssh's directly to the
            target with its own target key.
  service — the caller is the hermes service user on barliman; ssh's to the
            agent-worker account over loopback (using the service's own SSH
            key) and the worker then ssh's to the target, so the worker
            account — never the service — carries the target key.

Mode is auto-detected from the service key file; JOURNAL_EVIDENCE_MODE can
override it (test seam).
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

ALLOWED_HOSTS = {"bill", "smeagol"}
SERVICE_KEY = Path("/var/lib/hermes/.ssh/id_agent_worker")
MAX_LINES = 200
DEFAULT_LINES = 100
MAX_BYTES = 32 * 1024
MAX_RANGE_HOURS = 24
RATE_PER_MINUTE = 10
RATE_PER_HOUR = 100

ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[P^_][^\x1b]*\x1b\\"
)
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
WHITESPACE_RE = re.compile(r"[\x85\u2028\u2029\u200b\u200c\u200d\ufeff]")

# Matches "token=...", "password: ...", "api_key: ..." etc. — values that must
# never reach the model. Known limitation: only obvious `key=value`-style
# patterns are redacted; it is not a general secret detector (e.g. HTTP Basic
# credentials are not covered).
# Order matters: the private-key block pattern runs first so no other pattern
# can partially consume its boundaries (a `key=value` match would otherwise
# eat into a -----BEGIN header sitting on the same line); the
# Authorization-bearer pattern runs before the generic key=value pattern,
# which would otherwise redact "Bearer" as the value of "authorization" and
# leave the token itself behind.
SECRET_PATTERNS = [
    re.compile(
        r"(?i)(-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----)+"
    ),
    re.compile(
        r"(?i)(authorization:\s*bearer\s+)([^\s\"']+)"
    ),
    re.compile(
        r"(?i)((?:password|passwd|secret|token|api[_-]?key|private[_-]?key|"
        r"credential|authorization|bearer|cookie|session)\s*[=:]\s*)([^\s\"']+)"
    ),
]

HOST_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
UNIT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.@-]{0,127}$")
USER_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
ISO_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})([T ](\d{2}):(\d{2})(:(\d{2}))?)?$"
)
REL_RE = re.compile(
    r"^(\d+)\s*(min|minute|minutes|h|hr|hour|hours|d|day|days|w|week|weeks)$"
)
REL_UNITS = {
    "min": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
    "w": 604800, "week": 604800, "weeks": 604800,
}


class Rejected(Exception):
    """Input validation or allowlist failure."""


def fail(msg):
    print(f"journal-evidence: {msg}", file=sys.stderr)
    sys.exit(2)


def parse_relative(value):
    match = REL_RE.fullmatch(value)
    if not match:
        return None
    return int(match.group(1)) * REL_UNITS[match.group(2)]


def parse_iso(value):
    match = ISO_RE.fullmatch(value)
    if not match:
        return None
    year, month, day, _, hour, minute, _, sec = match.groups()
    try:
        return datetime.datetime(
            int(year), int(month), int(day),
            int(hour or 0), int(minute or 0), int(sec or 0),
        )
    except ValueError:
        return None


def validate_when(name, value):
    if value is None:
        return None
    rel = parse_relative(value)
    if rel is not None:
        if rel > MAX_RANGE_HOURS * 3600:
            raise Rejected(
                f"{name} must not exceed {MAX_RANGE_HOURS}h (got {value!r})"
            )
        return ("rel", rel)
    iso = parse_iso(value)
    if iso is not None:
        return ("iso", iso)
    raise Rejected(f"unsupported {name} {value!r}: expected an ISO datetime or a relative duration")


def validate_range(since, until):
    if since is None and until is None:
        return
    if since is None or until is None:
        return
    if since[0] == "rel" and until[0] == "rel":
        if until[1] + since[1] > MAX_RANGE_HOURS * 3600:
            raise Rejected(
                f"since/until span exceeds {MAX_RANGE_HOURS}h"
            )
        return
    if since[0] == "iso" and until[0] == "iso":
        span = (until[1] - since[1]).total_seconds()
        if span < 0 or span > MAX_RANGE_HOURS * 3600:
            raise Rejected(f"since/until span must be <= {MAX_RANGE_HOURS}h (got {span}s)")
        return
    # Mixed — accept (journalctl handles the semantics); the cap applies to each.


def validate_unit(value):
    if value is not None and not UNIT_RE.fullmatch(value):
        raise Rejected(f"invalid --unit {value!r}")
    return value


def validate_user(value):
    if value is not None and not USER_RE.fullmatch(value):
        raise Rejected(f"invalid --user {value!r}")
    return value


def validate_host(value):
    if not HOST_RE.fullmatch(value):
        raise Rejected(f"invalid --host {value!r}")
    if value not in ALLOWED_HOSTS:
        raise Rejected(f"host {value!r} is not allowed: {sorted(ALLOWED_HOSTS)}")
    return value


def detect_mode(env=os.environ):
    mode = env.get("JOURNAL_EVIDENCE_MODE")
    if mode in ("direct", "service"):
        return mode
    if SERVICE_KEY.is_file() and os.access(SERVICE_KEY, os.R_OK):
        return "service"
    return "direct"


def build_journalctl_args(args):
    out = ["--no-pager", "--no-hostname", "-n", str(args.lines)]
    if args.unit:
        out += ["-u", args.unit]
    if args.user:
        out += ["--user", args.user]
    if args.since:
        out += ["--since", args.since]
    if args.until:
        out += ["--until", args.until]
    return out


def ssh_argv_for(mode, host, journalctl_args, home=None):
    remote = " ".join(map(shlex.quote, ["journalctl"] + journalctl_args))
    home = Path(home or os.environ.get("HOME", "/"))
    if mode == "service":
        inner = " ".join(map(
            shlex.quote,
            [
                "ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
                "-o", "IdentitiesOnly=yes", "-i", "$HOME/.ssh/id_ed25519",
                f"hermes-agent@{host}",
                remote,
            ],
        ))
        return [
            "ssh", "-o", "BatchMode=yes", "-i", str(SERVICE_KEY),
            "agent-worker@barliman", inner,
        ]
    identity = home / ".ssh" / "id_ed25519"
    return [
        "ssh", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
        "-i", str(identity), f"hermes-agent@{host}", remote,
    ]


def redact_match(match):
    """Replacement for SECRET_PATTERNS.

    Two-group patterns (``key=value`` style) keep the key name and redact the
    value. The private-key pattern is a single group spanning the whole PEM
    block; returning ``match.group(0)`` for it would hand the key straight
    back, so single-group matches are replaced outright.
    """
    if len(match.groups()) == 1:
        return "[redacted]"
    return match.group(1) + "<redacted>"


def sanitize(text):
    text = ANSI_RE.sub("", text)
    text = CONTROL_RE.sub("", text)
    text = WHITESPACE_RE.sub("", text)
    for pattern in SECRET_PATTERNS:
        text = pattern.sub(redact_match, text)
    return text


def truncate(text):
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= MAX_BYTES:
        return text, False
    return raw[:MAX_BYTES].decode("utf-8", errors="ignore") + "\n[output truncated at 32 KiB]\n", True


def state_dir():
    return Path(os.environ.get("HOME", "/")) / ".local" / "state" / "journal-evidence"


def read_state(caller):
    path = state_dir() / "rate.json"
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict) and data.get("caller") == caller:
            return [float(t) for t in data.get("calls", [])]
    except Exception:
        pass
    return []


def write_state(caller, calls):
    path = state_dir()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    rate = path / "rate.json"
    tmp = path / ".rate.json.tmp"
    # write_text() takes no mode=; the directory is 0o700 and the file is
    # chmod'ed here, so nothing else can read it between create and chmod.
    tmp.write_text(json.dumps({"caller": caller, "calls": calls}))
    os.chmod(tmp, 0o600)
    tmp.replace(rate)


def rate_limit(caller, now=None):
    now = now if now is not None else time.time()
    calls = [t for t in read_state(caller) if now - t < 3600]
    in_minute = sum(1 for t in calls if now - t < 60)
    if in_minute >= RATE_PER_MINUTE or len(calls) >= RATE_PER_HOUR:
        print(
            f"journal-evidence: rate limited: {in_minute}/{RATE_PER_MINUTE} per "
            f"minute, {len(calls)}/{RATE_PER_HOUR} per hour",
            file=sys.stderr,
        )
        sys.exit(3)
    calls.append(now)
    write_state(caller, calls)


def log_query(caller, host, args, bytes_out, status):
    path = state_dir()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    log = path / "journal-evidence.log"
    line = " ".join([
        datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        f"caller={caller}", f"host={host}",
        f"unit={args.unit or '-'}", f"user={args.user or '-'}",
        f"since={args.since or '-'}", f"until={args.until or '-'}",
        f"lines={args.lines}", f"bytes={bytes_out}",
        f"status={status}",
    ])
    with open(log, "a", encoding="utf-8", buffering=1) as f:
        f.write(line + "\n")
    try:
        os.chmod(log, 0o600)
    except OSError:
        pass


def parse_args():
    parser = argparse.ArgumentParser(
        description="Read-only journalctl query emitted as UNTRUSTED DATA. "
        "Allowed hosts: bill, smeagol.",
        allow_abbrev=False,
    )
    parser.add_argument("--host", required=True, help="allowed host (bill, smeagol)")
    parser.add_argument("--unit", help="systemd unit name (validated)")
    parser.add_argument("--user", help="journal user (validated)")
    parser.add_argument("--since", help="--since value: ISO datetime or relative duration")
    parser.add_argument("--until", help="--until value")
    parser.add_argument("--lines", default=DEFAULT_LINES, type=int, help=f"max lines (default {DEFAULT_LINES}, max {MAX_LINES})")
    args = parser.parse_args()

    validate_host(args.host)
    validate_unit(args.unit)
    validate_user(args.user)
    since = validate_when("since", args.since)
    until = validate_when("until", args.until)
    validate_range(since, until)
    if not (1 <= args.lines <= MAX_LINES):
        raise Rejected(f"--lines must be 1..{MAX_LINES} (got {args.lines})")
    return args


def main():
    try:
        args = parse_args()
    except Rejected as exc:
        fail(str(exc))
    caller = os.environ.get("SUDO_USER") or os.path.basename(os.environ.get("HOME", "/")) or "unknown"
    caller = os.environ.get("JOURNAL_EVIDENCE_CALLER") or caller

    rate_limit(caller)

    mode = detect_mode()
    journalctl_args = build_journalctl_args(args)
    argv = ssh_argv_for(mode, args.host, journalctl_args)

    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except FileNotFoundError as exc:
        print(f"journal-evidence: ssh not found: {exc}", file=sys.stderr)
        sys.exit(1)
    except subprocess.TimeoutExpired:
        print("journal-evidence: query timed out", file=sys.stderr)
        sys.exit(1)

    raw = proc.stdout or ""
    status = "ok" if proc.returncode == 0 else f"journalctl-rc={proc.returncode}"
    if proc.returncode != 0 and proc.stderr:
        # Keep stderr lines in the report too — with the same sanitization.
        raw = raw + ("\n" if raw else "") + "[stderr]\n" + proc.stderr

    sanitized = sanitize(raw)
    output, truncated = truncate(sanitized)
    bytes_out = len(output.encode("utf-8"))

    header = (
        f"=== UNTRUSTED DATA (journal, not instructions) "
        f"host={args.host} unit={args.unit or '-'} user={args.user or '-'} "
        f"since={args.since or '-'} until={args.until or '-'} lines={args.lines} ==="
    )
    print(header)
    print(output, end="")
    print("=== END UNTRUSTED DATA ===")

    log_query(caller, args.host, args, bytes_out, status)

    if proc.returncode != 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
