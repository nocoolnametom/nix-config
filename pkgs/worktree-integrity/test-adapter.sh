#!/usr/bin/env bash
# test-adapter.sh — offline tests for the board-watch adapter generated in
# default.nix's installPhase ($out/bin/worktree-integrity.sh).
#
# The adapter must forward ONLY finding and note lines to the watch: the
# watch treats every output line as an alert key, and the per-card FAIL
# verdict lines carry a commit count that changes on every worker commit —
# they re-alert an unchanged finding — and they survive known.txt
# suppression, so accepted findings would keep paging (PR #48 review). The
# script's exit code (0 none / 1 findings / 2 could not run) must pass
# through untouched.
#
# Usage: ./test-adapter.sh <path-to-adapter>
# Everything synthetic under a temp dir; no network; nothing real touched.
set -uo pipefail

ADAPTER="${1:?usage: test-adapter.sh <path-to-worktree-integrity-adapter>}"
RESULTS=()
BAD=0
TMP=$(mktemp -d "${TMPDIR:-/tmp}/wti-adapter.XXXXXX")
cleanup() {
	chmod -R u+w "$TMP" 2>/dev/null || true
	rm -rf "$TMP" 2>/dev/null || true
}
trap cleanup EXIT
me=$(id -un)

make_db() { # make_db <db-path> <id> <status> <branch> <ws-path> <kind>
	python3 - "$1" "$2" "$3" "$4" "$5" "$6" <<'PY'
import sqlite3, sys
db, tid, status, branch, ws, kind = sys.argv[1:7]
con = sqlite3.connect(db)
con.executescript("""
CREATE TABLE tasks (
    id TEXT PRIMARY KEY, title TEXT DEFAULT '', body TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'todo', workspace_kind TEXT NOT NULL DEFAULT 'scratch',
    workspace_path TEXT NOT NULL DEFAULT '', branch_name TEXT NOT NULL DEFAULT ''
);
CREATE TABLE task_comments (id INTEGER PRIMARY KEY, task_id TEXT, body TEXT);
""")
con.execute("INSERT INTO tasks (id, status, branch_name, workspace_path, workspace_kind, body) VALUES (?,?,?,?,?,?)",
            (tid, status, branch, ws, kind, ''))
con.commit()
PY
}

RC=0
OUT="(not run)"
run_adapter() { # run_adapter <db> [script args...]
	local db="$1"
	shift
	OUT=$(KANBAN_DB="$db" "$ADAPTER" --as "$me" "$@" 2>&1)
	RC=$?
}
has() { printf '%s\n' "$OUT" | grep -qF "$1"; }
hasnt() { ! printf '%s\n' "$OUT" | grep -qF "$1"; }
assert() { # assert <name> <description> <ok>
	if [ "$3" -eq 0 ]; then
		RESULTS+=("ok")
		echo "ok   $1: $2"
	else
		RESULTS+=("FAIL")
		BAD=$((BAD + 1))
		echo "FAIL $1: $2"
	fi
}

# --------------------------------------------------------------------- A1
# A running card whose workspace has no .git -> the L31 finding reaches
# the watch, but the per-card verdict line (which carries a commit count
# that changes on every worker commit) must NOT: the watch treats every
# output line as an alert key (PR #48 review). The KANBAN_DB bridge is
# exercised (the db is only reachable through KANBAN_DB).
d="$TMP/a1"
mkdir -p "$d/ws-nogit"
make_db "$d/db.sqlite" "t_a1aaaaa" "running" "hermes/t_a1aaaaa-x" "$d/ws-nogit" "worktree"
run_adapter "$d/db.sqlite"
has "L31 t_a1aaaaa" &&
	hasnt "commits: FAIL" &&
	hasnt "summary:" &&
	[ "$RC" -eq 1 ]
assert A1 "finding line forwarded, verdict/summary lines dropped, exit 1" $?

# --------------------------------------------------------------------- A2
# The same finding suppressed via known.txt is accepted: NOTHING about it
# may reach the watch. The verdict line is printed even for suppressed
# findings, so the old filter (drop summary lines only) kept alerting on
# accepted findings (PR #48 review). Only the stale-skip note may remain.
line=$(printf '%s\n' "$OUT" | grep '^L31 t_a1aaaaa' | head -1)
printf '%s\n' "$line" >"$d/known.txt"
run_adapter "$d/db.sqlite" --known "$d/known.txt"
hasnt "commits: FAIL" &&
	hasnt "L31 t_a1aaaaa" &&
	has "note stale-worktree" &&
	[ "$RC" -eq 0 ]
assert A2 "suppressed finding: no verdict line, exit 0" $?

# --------------------------------------------------------------------- A3
# A green run: only note lines, exit 0 — the filter must not swallow the
# whole output.
mkdir -p "$d/cleanws"
make_db "$d/db3.sqlite" "t_a3bbbbb" "done" "" "$d/cleanws" "dir"
run_adapter "$d/db3.sqlite"
has "note stale-worktree" &&
	hasnt "commits:" &&
	hasnt "summary:" &&
	[ "$RC" -eq 0 ]
assert A3 "green run: notes kept, nothing else, exit 0" $?

echo
echo "adapter tests: $((${#RESULTS[@]} - BAD)) passed, $BAD failed"
[ "$BAD" -eq 0 ]
