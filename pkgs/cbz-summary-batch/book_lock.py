"""Persistent, fail-closed per-book reservations shared by batch and cleanup."""
import argparse
import hashlib
import json
import os
import secrets
import shlex
import socket
import subprocess
import sys
from typing import NamedTuple

DEFAULT_DIR = "/var/lib/cbz-summary-batch-locks"


class Reservation(NamedTuple):
    directory: str
    owner: str


def reservation(lock_dir, path, stage):
    if not os.path.isabs(lock_dir) or not os.path.isabs(path):
        raise ValueError("reservation directory and book path must be absolute")
    path = os.path.normpath(path)
    name = hashlib.sha256(os.fsencode(path)).hexdigest()
    owner = json.dumps({"path": path, "stage": stage, "host": socket.gethostname(), "pid": os.getpid(),
                        "token": secrets.token_hex(16)}, ensure_ascii=True, separators=(",", ":"))
    return Reservation(os.path.join(lock_dir, name), owner)


def acquire_script(lock):
    directory, owner = map(shlex.quote, lock)
    parent = shlex.quote(os.path.dirname(lock.directory))
    return (f"set -eu; umask 007; d={directory}; owner={owner}; "
            'if mkdir -- "$d" 2>/dev/null; then '
            'printf "%s" "$owner" > "$d/owner"; '
            'elif [ -d "$d" ]; then '
            'if [ ! -f "$d/owner" ]; then printf "busy\\n"; exit 0; fi; '
            'existing=$(cat -- "$d/owner"); '
            'if [ "$existing" != "$owner" ]; then '
            'printf "busy\\n"; exit 0; fi; '
            'else echo "cannot create reservation" >&2; exit 1; fi; '
            f'sync -- "$d/owner" "$d" {parent}; printf "acquired\\n"')


def release_script(lock):
    directory, owner = map(shlex.quote, lock)
    parent = shlex.quote(os.path.dirname(lock.directory))
    return (f"set -eu; d={directory}; owner={owner}; "
            'if [ ! -e "$d" ]; then printf "released\\n"; exit 0; fi; '
            'if [ ! -f "$d/owner" ] || [ "$(cat -- "$d/owner")" != "$owner" ]; then '
            'echo "reservation owner mismatch" >&2; exit 1; fi; '
            'rm -- "$d/owner"; rmdir -- "$d"; '
            f'sync -- {parent}; printf "released\\n"')


def acquired(result):
    if result.returncode:
        raise RuntimeError(f"reservation failed: {result.stderr.decode(errors='replace').strip()}")
    if result.stdout == b"acquired\n":
        return True
    if result.stdout == b"busy\n":
        return False
    raise RuntimeError("unexpected reservation response")


def released(result):
    if result.returncode or result.stdout != b"released\n":
        raise RuntimeError(f"reservation release failed: {result.stderr.decode(errors='replace').strip()}")


def acquire_local(lock_dir, path, stage):
    lock = reservation(lock_dir, os.path.abspath(path), stage)
    result = subprocess.run(["bash", "-c", acquire_script(lock)], capture_output=True)
    return lock if acquired(result) else None


def release_local(lock):
    released(subprocess.run(["bash", "-c", release_script(lock)], capture_output=True))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run a command while holding a persistent per-book reservation.")
    parser.add_argument("--lock-dir", default=DEFAULT_DIR)
    parser.add_argument("--book", required=True, help="book's absolute path on the library host")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not os.path.isabs(args.book) or not command:
        parser.error("--book must be absolute and a command is required after --")
    try:
        lock = acquire_local(args.lock_dir, args.book, "cleanup")
        if lock is None:
            print("book is reserved; skipped", file=sys.stderr)
            return 75
        try:
            result = subprocess.run(command)
            if result.returncode == 75:
                print("cbz-book-lock: command exited 75, not a reservation conflict", file=sys.stderr)
                return 1
            return result.returncode if result.returncode >= 0 else 128 - result.returncode
        finally:
            release_local(lock)
    except (OSError, ValueError, RuntimeError) as e:
        print(f"cbz-book-lock: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
