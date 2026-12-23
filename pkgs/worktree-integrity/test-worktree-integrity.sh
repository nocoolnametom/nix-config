#!/usr/bin/env bash
# test-worktree-integrity.sh — offline tests for worktree-integrity.sh.
#
# Everything is synthetic: bare "origin" repos, clones, worktrees and a
# synthetic kanban.db, all under a temp dir. No network, no writes outside
# the temp dir, nothing real is touched. Requires: bash, git, python3
# (sqlite3 module); the sqlite3 CLI is optional — only T14 exercises the
# CLI path and it skips, with a reason, when the CLI is absent.
# Run:  ./test-worktree-integrity.sh
#
# Coverage:
#   T1  L31 missing .git inside a repo tree (PR #38 shape)      -> finding
#   T2  L31 workspace outside any repo (PR #38 shape)           -> finding
#   T3  L36 branch cut from dirty main-checkout HEAD, carrying
#       unpushed commits (PR #43 shape)                         -> finding
#   T4  clean worktree from origin/main + one worker commit     -> ok, exit 0
#   T5  workspace on the wrong branch                           -> finding
#   T6  detached HEAD                                           -> finding
#   T7a named parent ("base: <sha>") not in branch history      -> finding
#   T7b named parent present in branch history                  -> ok
#   T7c two different named parents -> ambiguity note, exit 0
#   T8a workspace dir not writable by the card's user (L39)     -> finding
#   T8b a workspace file not writable (L39, PR #44 file shape)  -> finding
#   T9  known.txt suppresses an accepted finding                -> exit 0
#   T10 unreadable database                                     -> exit 2
#   T11 non-worktree card: L39-only (clean ok / missing finding)
#   T12 one db with a clean and a contaminated card: per-card verdicts
#   T13 named parent in a COMMENT (the template's own rule):
#       a) not in branch history -> finding   b) present -> ok
#   T14  sqlite3 CLI path with python3 off PATH (no fallback): the
#       separator bug made every card invisible (0 checked, green) ->
#       the finding must appear (regression for the 2026-12-21 bug)
#   T15  L41 done card's worktree still holds its branch (the
#       t_8762c27f shape)                                     -> finding
#   T16  L41 archived card's worktree                         -> finding
#   T17  L41 worktree whose card row is missing (no-card)     -> finding
#   T17b no repo to scan (no --repo, nothing recorded)        -> skip note
#   T18  L41 active card's clean worktree                     -> ok, exit 0
#   T19  L41 done card's dirty worktree                       -> finding
#   T20  L41 repo inferred from recorded workspaces (no --repo) -> finding
#   T21  known.txt suppresses an L41 finding                  -> exit 0
#   T22  blocked card worktree + done card detached HEAD +
#       non-task-id directory under .worktrees                -> no finding
#   T23  directory with write but no execute under the workspace
#       (PR #48 review)                                       -> finding, exit 1
#   T24  unwritable nested directory under the workspace, files
#       inside stay writable (PR #48 review)                  -> finding, exit 1
#   T25  plain directory named like a task id under .worktrees
#       with no local .git (PR #48 review)                    -> note, not L41
#   T26  parent lookup query fails (no task_comments table)
#       (PR #48 review r2)                           -> exit 2, not green
#   T27  corrupt database: the sqlite error detail must reach
#       the alert (PR #48 review r2)                       -> exit 2
#   T28  unwritable branch ref directory under refs/heads
#       (PR #48 review r2)                                  -> finding, exit 1
#   T29  unwritable existing object fan-out directory
#       (PR #48 review r2)                                  -> finding, exit 1
#   T30  read-only .git pointer file of a linked worktree
#       (PR #48 review r2)                     -> no L39 finding, exit 0
#   T31  stale scan runs no git status, so a configured
#        core.fsmonitor command cannot run (PR #48 r2/r3)  -> hook not run
#   T32  unwritable objects/pack is NOT a fan-out directory
#       (PR #48 review r2 follow-up)         -> no L39 finding, exit 0
#   T33  stale-pass card-status query fails  -> exit 2, not
#       green (PR #48 review r3)
#   T34  stale scan must not execute a configured
#       filter.<name>.clean command (PR #48 review r3) -> filter not run

set -uo pipefail

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
CHECK="$SCRIPT_DIR/worktree-integrity.sh"
[ -x "$CHECK" ] || CHECK="bash $SCRIPT_DIR/worktree-integrity.sh"

PASS=0
FAIL=0
TMP=$(mktemp -d "${TMPDIR:-/tmp}/wti-test.XXXXXX")

# shellcheck disable=SC2329  # invoked via the EXIT trap, not directly
cleanup() {
	chmod -R u+w "$TMP" 2>/dev/null || true
	rm -rf "$TMP" 2>/dev/null || true
}
trap cleanup EXIT

me=$(id -un)

# Absolute bash path for the shebang of files the tests generate: the Nix
# build sandbox has no /usr/bin/env (PR #48 review round 3).
BASH_BIN=$(command -v bash)

# ------------------------------------------------------------------ helpers
# make_origin <dir> -> creates bare origin.git + clone "work" with commit A,
# then advances origin with commit D and returns paths via globals.
ORIGIN="" WORK="" OTHER=""
make_origin() {
	local d="$1"
	ORIGIN="$d/origin.git"
	WORK="$d/work"
	OTHER="$d/other"
	git init -q --bare -b main "$ORIGIN"
	git clone -q "$ORIGIN" "$WORK" 2>/dev/null
	git -C "$WORK" -c user.name=t -c user.email=t@example.com commit -q --allow-empty -m "A base"
	git -C "$WORK" push -q -u origin main
	# unpushed commits B and C on the main checkout (the PR #43 contamination source)
	git -C "$WORK" -c user.name=t -c user.email=t@example.com commit -q --allow-empty -m "B unpushed"
	git -C "$WORK" -c user.name=t -c user.email=t@example.com commit -q --allow-empty -m "C unpushed"
	# advance origin with commit D so origin/main != merge-base
	git clone -q "$ORIGIN" "$OTHER" 2>/dev/null
	git -C "$OTHER" -c user.name=t -c user.email=t@example.com commit -q --allow-empty -m "D upstream"
	git -C "$OTHER" push -q origin main
	git -C "$WORK" fetch -q origin
}

sha() { git -C "$1" rev-parse "$2"; }

# make_db <db-path> <id> <status> <branch> <ws-path> <kind> [body]
make_db() {
	python3 - "$1" "$2" "$3" "$4" "$5" "$6" "${7:-}" <<'PY'
import sqlite3, sys
db, tid, status, branch, ws, kind, body = sys.argv[1:8]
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
            (tid, status, branch, ws, kind, body))
con.commit()
PY
}

add_comment() { # add_comment <db> <id> <body>
	python3 - "$1" "$2" "$3" <<'PY'
import sqlite3, sys
db, tid, body = sys.argv[1:4]
con = sqlite3.connect(db)
con.execute("INSERT INTO task_comments (task_id, body) VALUES (?,?)", (tid, body))
con.commit()
PY
}

add_card() { # add_card <db> <id> <status> <branch> <ws-path> <kind>
	python3 - "$1" "$2" "$3" "$4" "$5" "$6" <<'PY'
import sqlite3, sys
db, tid, status, branch, ws, kind = sys.argv[1:7]
con = sqlite3.connect(db)
con.execute("INSERT INTO tasks (id, status, branch_name, workspace_path, workspace_kind) VALUES (?,?,?,?,?)",
            (tid, status, branch, ws, kind))
con.commit()
PY
}

OUT="" RC=0
run_check() { # run_check <db> [extra args...]
	local db="$1"
	shift
	OUT=$($CHECK --db "$db" --as "$me" "$@" 2>&1)
	RC=$?
}

assert() { # assert <name> <condition-description> <command-status>  (0 = all conditions held)
	local name="$1" desc="$2" ok="$3"
	if [ "$ok" = "0" ]; then
		PASS=$((PASS + 1))
		printf 'PASS %s (%s)\n' "$name" "$desc"
	else
		FAIL=$((FAIL + 1))
		printf 'FAIL %s (%s)\n--- output ---\n%s\n--------------\n' "$name" "$desc" "$OUT"
	fi
}

has() { case "$OUT" in *"$1"*) return 0 ;; *) return 1 ;; esac }
hasnt() { case "$OUT" in *"$1"*) return 1 ;; *) return 0 ;; esac }

# --------------------------------------------------------------------- T1
d="$TMP/t1"
mkdir -p "$d"
make_origin "$d"
mkdir -p "$d/work/subdir/ws" # inside the clone, no .git of its own
make_db "$d/db.sqlite" "t_t1aaaaa" "running" "hermes/t_t1aaaaa-x" "$d/work/subdir/ws" "worktree"
run_check "$d/db.sqlite"
has "L31 t_t1aaaaa" && has "t_t1aaaaa running branch=? base=? +? commits: FAIL" && [ "$RC" -eq 1 ]
ok=$?
assert T1 "missing .git resolves to ancestor repo, FAIL verdict, exit 1" "$ok"

# --------------------------------------------------------------------- T2
d="$TMP/t2"
mkdir -p "$d/ws"
make_origin "$d"
make_db "$d/db.sqlite" "t_t2bbbbb" "running" "hermes/t_t2bbbbb-x" "$d/ws" "worktree"
run_check "$d/db.sqlite"
has "L31 t_t2bbbbb" && has "not inside any git repo" && [ "$RC" -eq 1 ]
ok=$?
assert T2 "workspace outside any repo, exit 1" "$ok"

# --------------------------------------------------------------------- T3
d="$TMP/t3"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "hermes/t_t3ccccc-x" "$d/wt3" HEAD # cut from dirty HEAD
B=$(sha "$d/work" HEAD~1)
make_db "$d/db.sqlite" "t_t3ccccc" "running" "hermes/t_t3ccccc-x" "$d/wt3" "worktree"
run_check "$d/db.sqlite"
has "L36 t_t3ccccc" && has "unpushed main-checkout commit" && has "B unpushed" && [ "$RC" -eq 1 ]
ok=$?
assert T3 "wrong base carrying unpushed commits (PR #43 shape), exit 1" "$ok"

# --------------------------------------------------------------------- T4
d="$TMP/t4"
mkdir -p "$d"
make_origin "$d"
D=$(sha "$d/work" origin/main)
git -C "$d/work" worktree add -q -b "hermes/t_t4ddddd-x" "$d/wt4" origin/main
git -C "$d/wt4" -c user.name=t -c user.email=t@example.com commit -q --allow-empty -m "E worker commit"
make_db "$d/db.sqlite" "t_t4ddddd" "running" "hermes/t_t4ddddd-x" "$d/wt4" "worktree"
run_check "$d/db.sqlite"
has "t_t4ddddd running branch=hermes/t_t4ddddd-x" && has ": ok" && [ "$RC" -eq 0 ]
ok=$?
assert T4 "clean worktree passes, exit 0" "$ok"

# --------------------------------------------------------------------- T5
d="$TMP/t5"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "hermes/t_t5eeeee-x" "$d/wt5" origin/main
make_db "$d/db.sqlite" "t_t5eeeee" "running" "hermes/t_t5eeeee-WRONG" "$d/wt5" "worktree"
run_check "$d/db.sqlite"
has "branch t_t5eeeee workspace is on 'hermes/t_t5eeeee-x'; board expects 'hermes/t_t5eeeee-WRONG'" && [ "$RC" -eq 1 ]
ok=$?
assert T5 "wrong branch, exit 1" "$ok"

# --------------------------------------------------------------------- T6
d="$TMP/t6"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q --detach "$d/wt6" origin/main
make_db "$d/db.sqlite" "t_t6fffff" "running" "hermes/t_t6fffff-x" "$d/wt6" "worktree"
run_check "$d/db.sqlite"
has "branch t_t6fffff HEAD is detached" && [ "$RC" -eq 1 ]
ok=$?
assert T6 "detached HEAD, exit 1" "$ok"

# --------------------------------------------------------------------- T7a
d="$TMP/t7a"
mkdir -p "$d"
make_origin "$d"
B=$(sha "$d/work" HEAD~1) # unpushed commit, not in a branch cut from origin/main
git -C "$d/work" worktree add -q -b "hermes/t_t7aaaaa-x" "$d/wt7" origin/main
make_db "$d/db.sqlite" "t_t7aaaaa" "running" "hermes/t_t7aaaaa-x" "$d/wt7" "worktree" "Test-and-PR card.
base: $B
before starting, comment the base."
run_check "$d/db.sqlite"
has "named parent" && has "not in the branch history" && [ "$RC" -eq 1 ]
ok=$?
assert T7a "named parent not in history, exit 1" "$ok"

# --------------------------------------------------------------------- T7b
d="$TMP/t7b"
mkdir -p "$d"
make_origin "$d"
D=$(sha "$d/work" origin/main)
git -C "$d/work" worktree add -q -b "hermes/t_t7bbbbb-x" "$d/wt7" origin/main
git -C "$d/wt7" -c user.name=t -c user.email=t@example.com commit -q --allow-empty -m "E"
make_db "$d/db.sqlite" "t_t7bbbbb" "running" "hermes/t_t7bbbbb-x" "$d/wt7" "worktree" "Test-and-PR card.
base: $D
parent commit recorded."
run_check "$d/db.sqlite"
hasnt "L36" && hasnt "L31" && hasnt "branch t_" && [ "$RC" -eq 0 ]
ok=$?
assert T7b "named parent present passes, exit 0" "$ok"

# --------------------------------------------------------------------- T7c
d="$TMP/t7c"
mkdir -p "$d"
make_origin "$d"
D=$(sha "$d/work" origin/main)
git -C "$d/work" worktree add -q -b "hermes/t_t7ccccc-x" "$d/wt7" origin/main
make_db "$d/db.sqlite" "t_t7ccccc" "running" "hermes/t_t7ccccc-x" "$d/wt7" "worktree" "base: $D
earlier draft said base: $(sha "$d/work" HEAD~1)"
run_check "$d/db.sqlite"
has "named parent is ambiguous" && [ "$RC" -eq 0 ]
ok=$?
assert T7c "ambiguous named parent is a note, exit 0" "$ok"

# --------------------------------------------------------------------- T8a
d="$TMP/t8a"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "hermes/t_t8aaaaa-x" "$d/wt8" origin/main
chmod 500 "$d/wt8"
make_db "$d/db.sqlite" "t_t8aaaaa" "running" "hermes/t_t8aaaaa-x" "$d/wt8" "worktree"
run_check "$d/db.sqlite"
has "L39 t_t8aaaaa workspace not writable by $me" && [ "$RC" -eq 1 ]
ok=$?
assert T8a "unwritable workspace dir (L39), exit 1" "$ok"
chmod 700 "$d/wt8"

# --------------------------------------------------------------------- T8b
d="$TMP/t8b"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "hermes/t_t8bbbbb-x" "$d/wt8" origin/main
echo "fixture" >"$d/wt8/README.md"
git -C "$d/wt8" -c user.name=t -c user.email=t@example.com add README.md
git -C "$d/wt8" -c user.name=t -c user.email=t@example.com commit -q -m "F file"
chmod 444 "$d/wt8/README.md"
make_db "$d/db.sqlite" "t_t8bbbbb" "running" "hermes/t_t8bbbbb-x" "$d/wt8" "worktree"
run_check "$d/db.sqlite"
has "L39 t_t8bbbbb 1 of" && has "workspace files not writable by $me" && [ "$RC" -eq 1 ]
ok=$?
assert T8b "unwritable workspace file (L39, PR #44 shape), exit 1" "$ok"

# --------------------------------------------------------------------- T9
d="$TMP/t9"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "hermes/t_t9ccccc-x" "$d/wt9" HEAD # contaminated (T3 shape)
make_db "$d/db.sqlite" "t_t9ccccc" "running" "hermes/t_t9ccccc-x" "$d/wt9" "worktree"
run_check "$d/db.sqlite"
if [ "$RC" -eq 1 ]; then ok=0; else ok=1; fi
assert T9a "contaminated card found before suppression" "$ok"
line=$(printf '%s\n' "$OUT" | grep '^L36 t_t9ccccc' | head -1)
printf '%s\n' "# accepted in retro t_xxx: stale archived worktree" >"$d/known.txt"
printf '%s\n' "$line" >>"$d/known.txt"
run_check "$d/db.sqlite" --known "$d/known.txt"
has "1 suppressed as known" && [ "$RC" -eq 0 ]
ok=$?
assert T9b "known.txt suppresses the accepted finding, exit 0" "$ok"

# --------------------------------------------------------------------- T10
d="$TMP/t10"
mkdir -p "$d"
make_origin "$d"
make_db "$d/db.sqlite" "t_t10dddd" "running" "hermes/t_t10dddd-x" "$d" "worktree"
chmod 000 "$d/db.sqlite"
run_check "$d/db.sqlite"
[ "$RC" -eq 2 ] && has "not readable"
ok=$?
assert T10 "unreadable database exits 2, never green" "$ok"
chmod 644 "$d/db.sqlite"

# --------------------------------------------------------------------- T11
d="$TMP/t11"
mkdir -p "$d/cleanws" "$d"
make_origin "$d"
make_db "$d/db1.sqlite" "t_t11aaaaa" "running" "" "$d/cleanws" "dir"
run_check "$d/db1.sqlite"
[ "$RC" -eq 0 ] && hasnt "L39" && has "checked 0 active worktree card"
ok=$?
assert T11a "non-worktree card, clean dir: L39-only, no worktree verdict" "$ok"
make_db "$d/db2.sqlite" "t_t11bbbbb" "running" "" "$d/missing-ws" "dir"
run_check "$d/db2.sqlite"
has "workspace t_t11bbbbb workspace missing" && [ "$RC" -eq 1 ]
ok=$?
assert T11b "non-worktree card, missing dir: finding" "$ok"

# --------------------------------------------------------------------- T12
d="$TMP/t12"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "hermes/t_t12ccccc-x" "$d/wt12" origin/main # clean
git -C "$d/work" worktree add -q -b "hermes/t_t12ddddd-x" "$d/wt12bad" HEAD     # contaminated
D=$(sha "$d/work" origin/main)
python3 - "$d/db.sqlite" "$D" <<'PY'
import sqlite3, sys
db, dsha = sys.argv[1], sys.argv[2]
con = sqlite3.connect(db)
con.executescript("""
CREATE TABLE tasks (
    id TEXT PRIMARY KEY, title TEXT DEFAULT '', body TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'todo', workspace_kind TEXT NOT NULL DEFAULT 'scratch',
    workspace_path TEXT NOT NULL DEFAULT '', branch_name TEXT NOT NULL DEFAULT ''
);
CREATE TABLE task_comments (id INTEGER PRIMARY KEY, task_id TEXT, body TEXT);
""")
con.execute("INSERT INTO tasks (id, status, branch_name, workspace_path, workspace_kind) VALUES (?,?,?,?,?)",
            ("t_t12ccccc", "running", "hermes/t_t12ccccc-x", sys.argv[1].replace("db.sqlite", "wt12"), "worktree"))
con.execute("INSERT INTO tasks (id, status, branch_name, workspace_path, workspace_kind) VALUES (?,?,?,?,?)",
            ("t_t12ddddd", "running", "hermes/t_t12ddddd-x", sys.argv[1].replace("db.sqlite", "wt12bad"), "worktree"))
con.commit()
PY
run_check "$d/db.sqlite"
has "t_t12ccccc running branch=hermes/t_t12ccccc-x base=${D:0:8} +0 commits: ok" &&
	has "L36 t_t12ddddd" &&
	has "checked 2 active worktree card" && [ "$RC" -eq 1 ]
ok=$?
assert T12 "per-card verdicts in one run (clean ok + contaminated FAIL)" "$ok"

# --------------------------------------------------------------------- T13
# Named parent given in a COMMENT (the test-and-PR template requires the
# worker to comment the exact parent commit before starting) — exercises
# named_parent's task_comments path, which the body-only T7 tests miss.
d="$TMP/t13"
mkdir -p "$d"
make_origin "$d"
B=$(sha "$d/work" HEAD~1) # unpushed commit, not in a branch cut from origin/main
D=$(sha "$d/work" origin/main)
git -C "$d/work" worktree add -q -b "hermes/t_t13aaaaa-x" "$d/wt13" origin/main
make_db "$d/db1.sqlite" "t_t13aaaaa" "running" "hermes/t_t13aaaaa-x" "$d/wt13" "worktree" ""
add_comment "$d/db1.sqlite" "t_t13aaaaa" "base: $B"
run_check "$d/db1.sqlite"
has "named parent" && has "not in the branch history" && [ "$RC" -eq 1 ]
ok=$?
assert T13a "named parent in a comment, not in history, exit 1" "$ok"
git -C "$d/work" worktree add -q -b "hermes/t_t13bbbbb-x" "$d/wt13b" origin/main
make_db "$d/db2.sqlite" "t_t13bbbbb" "running" "hermes/t_t13bbbbb-x" "$d/wt13b" "worktree" ""
add_comment "$d/db2.sqlite" "t_t13bbbbb" "base: $D"
run_check "$d/db2.sqlite"
hasnt "L36" && hasnt "L31" && hasnt "branch t_" && [ "$RC" -eq 0 ]
ok=$?
assert T13b "named parent in a comment, present, exit 0" "$ok"

# --------------------------------------------------------------------- T14
# Regression for the 2026-12-21 live-board bug: -cmd ".separator $'\x1f'"
# passed the literal text $'\x1f' to sqlite3 as the field separator, so no
# field ever split on IFS=$'\x1f' and every active card looked invisible
# (0 checked, exit 0 — silently green). The deployed board-watch unit runs
# the sqlite3 CLI, so this path must be proven with the CLI present and
# python3 off PATH (no fallback masking it).
if command -v sqlite3 >/dev/null 2>&1; then
	d="$TMP/t14"
	mkdir -p "$d"
	make_origin "$d"
	git -C "$d/work" worktree add -q -b "hermes/t_t14aaaaa-x" "$d/wt14" HEAD # contaminated (T3 shape)
	make_db "$d/db.sqlite" "t_t14aaaaa" "running" "hermes/t_t14aaaaa-x" "$d/wt14" "worktree"
	fakebin="$TMP/t14bin"
	mkdir -p "$fakebin"
	t14_skip=0
	for t in bash git id stat find grep sed dirname sqlite3; do
		p=$(command -v "$t") || {
			printf 'SKIP T14 (needed tool %s not on PATH)\n' "$t"
			t14_skip=1
			break
		}
		ln -s "$p" "$fakebin/$t"
	done
	if [ "$t14_skip" -eq 0 ]; then
		OUT=$(PATH="$fakebin" bash "$SCRIPT_DIR/worktree-integrity.sh" --db "$d/db.sqlite" --as "$me" --no-write-check 2>&1)
		RC=$?
		has "L36 t_t14aaaaa" && has "checked 1 active worktree card" && hasnt "checked 0 active worktree card" && [ "$RC" -eq 1 ]
		ok=$?
		assert T14 "sqlite3 CLI path (python3 off PATH) parses cards; separator fix" "$ok"
	fi
else
	printf 'SKIP T14 (no sqlite3 CLI on PATH; cannot exercise the CLI path here)\n'
fi

# --------------------------------------------------------------------- T15
# The t_8762c27f shape (L41): a completed card's worktree still holds the
# branch a follow-up card needs, so git worktree add refuses at spawn.
d="$TMP/t15"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "nix-config/t_15aaaaaa-x" "$d/work/.worktrees/t_15aaaaaa" origin/main
make_db "$d/db.sqlite" "t_15aaaaaa" "done" "nix-config/t_15aaaaaa-x" "$d/work/.worktrees/t_15aaaaaa" "worktree"
run_check "$d/db.sqlite" --repo "$d/work"
has "L41 t_15aaaaaa stale worktree still holds branch nix-config/t_15aaaaaa-x" &&
	has "(card done)" &&
	has "t_15aaaaaa done branch=nix-config/t_15aaaaaa-x: FAIL" &&
	has "checked 0 active worktree card" &&
	[ "$RC" -eq 1 ]
ok=$?
assert T15 "done card's worktree holds its branch (t_8762c27f shape), exit 1" "$ok"

# --------------------------------------------------------------------- T16
d="$TMP/t16"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "nix-config/t_16bbbbbb-x" "$d/work/.worktrees/t_16bbbbbb" origin/main
make_db "$d/db.sqlite" "t_16bbbbbb" "archived" "nix-config/t_16bbbbbb-x" "$d/work/.worktrees/t_16bbbbbb" "worktree"
run_check "$d/db.sqlite" --repo "$d/work"
has "L41 t_16bbbbbb" && has "(card archived)" && [ "$RC" -eq 1 ]
ok=$?
assert T16 "archived card's worktree, exit 1" "$ok"

# --------------------------------------------------------------------- T17
# The worktree outlived its card row (board purged the card, not the tree).
d="$TMP/t17"
mkdir -p "$d/cleanws" "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "nix-config/t_17cccccc-x" "$d/work/.worktrees/t_17cccccc" origin/main
make_db "$d/db.sqlite" "t_t17zzzzz" "running" "" "$d/cleanws" "dir"
run_check "$d/db.sqlite" --repo "$d/work"
has "L41 t_17cccccc" && has "(card no-card)" &&
	has "t_17cccccc no-card branch=nix-config/t_17cccccc-x: FAIL" && [ "$RC" -eq 1 ]
ok=$?
assert T17 "worktree whose card row is missing, exit 1" "$ok"

# --------------------------------------------------------------------- T17b
d="$TMP/t17b"
mkdir -p "$d/cleanws" "$d"
make_origin "$d"
make_db "$d/db.sqlite" "t_t17byyyy" "running" "" "$d/cleanws" "dir"
run_check "$d/db.sqlite"
has "stale-worktree check skipped: no --repo given" &&
	has "stale-worktrees: 0 repo(s), 0 worktree(s), 0 finding(s), 0 suppressed as known" &&
	[ "$RC" -eq 0 ]
ok=$?
assert T17b "no repo to scan: skip note, exit 0" "$ok"

# --------------------------------------------------------------------- T18
d="$TMP/t18"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "hermes/t_18dddddd-x" "$d/work/.worktrees/t_18dddddd" origin/main
make_db "$d/db.sqlite" "t_18dddddd" "running" "hermes/t_18dddddd-x" "$d/work/.worktrees/t_18dddddd" "worktree"
run_check "$d/db.sqlite" --repo "$d/work"
has "t_18dddddd running branch=hermes/t_18dddddd-x: ok" &&
	has "checked 1 active worktree card" && hasnt "L41" && [ "$RC" -eq 0 ]
ok=$?
assert T18 "active card's clean worktree: ok verdict, exit 0" "$ok"

# --------------------------------------------------------------------- T19
# The stale scan inspects no content (PR #48 review round 3 removed the
# git status run: it can execute worker-configured filter/fsmonitor
# commands as the check user), so a dirty worktree is not described as
# dirty — but a done card's worktree still holding its branch is a
# finding either way.
d="$TMP/t19"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "nix-config/t_19cccccc-x" "$d/work/.worktrees/t_19cccccc" origin/main
echo "uncommitted draft" >"$d/work/.worktrees/t_19cccccc/draft.txt"
make_db "$d/db.sqlite" "t_19cccccc" "done" "nix-config/t_19cccccc-x" "$d/work/.worktrees/t_19cccccc" "worktree"
run_check "$d/db.sqlite" --repo "$d/work"
has "L41 t_19cccccc" && has "t_19cccccc done branch=nix-config/t_19cccccc-x: FAIL" && [ "$RC" -eq 1 ]
ok=$?
assert T19 "done card's dirty worktree still flagged (content not inspected), exit 1" "$ok"

# --------------------------------------------------------------------- T20
# No --repo: the repo is inferred from worktree workspaces recorded in the
# board (the done card's workspace still names the repo).
d="$TMP/t20"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "hermes/t_20dddddd-x" "$d/work/.worktrees/t_20dddddd" origin/main
git -C "$d/work" worktree add -q -b "nix-config/t_20eeeeee-x" "$d/work/.worktrees/t_20eeeeee" origin/main
make_db "$d/db.sqlite" "t_20dddddd" "running" "hermes/t_20dddddd-x" "$d/work/.worktrees/t_20dddddd" "worktree"
add_card "$d/db.sqlite" "t_20eeeeee" "done" "nix-config/t_20eeeeee-x" "$d/work/.worktrees/t_20eeeeee" "worktree"
run_check "$d/db.sqlite"
has "L41 t_20eeeeee" && has "(card done)" &&
	has "checked 1 active worktree card" && hasnt "stale-worktree check skipped" &&
	[ "$RC" -eq 1 ]
ok=$?
assert T20 "repo inferred from recorded workspaces (no --repo), exit 1" "$ok"

# --------------------------------------------------------------------- T21
d="$TMP/t21"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "nix-config/t_21cccccc-x" "$d/work/.worktrees/t_21cccccc" origin/main
make_db "$d/db.sqlite" "t_21cccccc" "done" "nix-config/t_21cccccc-x" "$d/work/.worktrees/t_21cccccc" "worktree"
run_check "$d/db.sqlite" --repo "$d/work"
if [ "$RC" -eq 1 ]; then ok=0; else ok=1; fi
assert T21a "stale finding found before suppression" "$ok"
line=$(printf '%s\n' "$OUT" | grep '^L41 t_21cccccc' | head -1)
printf '%s\n' "# accepted in retro t_xxx: stale worktree, branch reclaimed by hand" >"$d/known.txt"
printf '%s\n' "$line" >>"$d/known.txt"
run_check "$d/db.sqlite" --repo "$d/work" --known "$d/known.txt"
has "1 suppressed as known" &&
	has "stale-worktrees: 1 repo(s), 1 worktree(s), 0 finding(s), 1 suppressed as known" &&
	[ "$RC" -eq 0 ]
ok=$?
assert T21b "known.txt suppresses the L41 finding, exit 0" "$ok"

# --------------------------------------------------------------------- T22
# Green shapes: a blocked card's worktree (card alive), a done card whose
# HEAD is detached (holds no branch, cannot deadlock), and a directory
# under .worktrees that is not a task id (hand-made, not the board's).
d="$TMP/t22"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "hermes/t_22aaaaaa-x" "$d/work/.worktrees/t_22aaaaaa" origin/main
git -C "$d/work" worktree add -q --detach "$d/work/.worktrees/t_22bbbbbb" origin/main
git -C "$d/work" worktree add -q -b "manual/wt" "$d/work/.worktrees/manual-wt" origin/main
make_db "$d/db.sqlite" "t_22aaaaaa" "blocked" "hermes/t_22aaaaaa-x" "$d/work/.worktrees/t_22aaaaaa" "worktree"
add_card "$d/db.sqlite" "t_22bbbbbb" "done" "" "$d/work/.worktrees/t_22bbbbbb" "worktree"
run_check "$d/db.sqlite" --repo "$d/work"
has "t_22aaaaaa blocked branch=hermes/t_22aaaaaa-x: ok" &&
	has "t_22bbbbbb done branch=-: ok" &&
	has "HEAD is detached" && hasnt "L41" && hasnt "manual-wt" &&
	[ "$RC" -eq 0 ]
ok=$?
assert T22 "blocked card + done detached HEAD + non-task-id dir: no finding, exit 0" "$ok"

# --------------------------------------------------------------------- T23
# PR #48 review: a directory with write but NO execute for the target user
# is useless — the worker cannot enter it, so cannot create or delete files
# in it. The workspace root cannot carry this shape (git commands need to
# traverse it), so a nested directory does; the test runs as the owner, so
# mode 0600 (owner rw-, no x) stands in for the review's group-write-
# without-group-execute shape.
d="$TMP/t23"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "hermes/t_t23aaaaa-x" "$d/wt23" origin/main
mkdir "$d/wt23/nested"
chmod 0600 "$d/wt23/nested"
make_db "$d/db.sqlite" "t_t23aaaaa" "running" "hermes/t_t23aaaaa-x" "$d/wt23" "worktree"
run_check "$d/db.sqlite"
has "L39 t_t23aaaaa" && has "workspace directories not writable by $me" && [ "$RC" -eq 1 ]
ok=$?
assert T23 "directory with write but no execute (L39), exit 1" "$ok"
chmod 0700 "$d/wt23/nested"

# --------------------------------------------------------------------- T24
# PR #48 review: a workspace with a group-writable 0664 file under a
# mode-0755 hermes-owned src/ passed L39 although the worker cannot create
# or delete files in src/. The test runs as the owner, so src/ at 0555
# stands in for that shape: the file inside stays writable, the directory
# does not.
d="$TMP/t24"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "hermes/t_t24bbbbb-x" "$d/wt24" origin/main
mkdir -p "$d/wt24/src"
echo "fixture" >"$d/wt24/src/f.txt"
chmod 0555 "$d/wt24/src"
make_db "$d/db.sqlite" "t_t24bbbbb" "running" "hermes/t_t24bbbbb-x" "$d/wt24" "worktree"
run_check "$d/db.sqlite"
has "L39 t_t24bbbbb" && has "1 of 1 workspace directories not writable by $me" && [ "$RC" -eq 1 ]
ok=$?
assert T24 "unwritable nested directory under workspace (L39), exit 1" "$ok"
chmod 0755 "$d/wt24/src"

# --------------------------------------------------------------------- T25
# PR #48 review: an ordinary directory named like a task id under
# .worktrees (no local .git) passed the stale scan because git resolves the
# PARENT checkout from it — the verdict then reported the parent's branch
# as held here: a false L41 with an invalid removal recommendation.
d="$TMP/t25"
mkdir -p "$d"
make_origin "$d"
mkdir -p "$d/work/.worktrees/t_25cccccc"
make_db "$d/db.sqlite" "t_25cccccc" "done" "" "" "worktree"
run_check "$d/db.sqlite" --repo "$d/work"
has "t_25cccccc directory under .worktrees is not a git worktree" &&
	hasnt "L41" &&
	[ "$RC" -eq 0 ]
ok=$?
assert T25 "plain dir under .worktrees: note not L41, exit 0" "$ok"

# --------------------------------------------------------------------- T26
# PR #48 review round 2: a failed parent lookup returned success with
# NP_RESULT empty, so a card passed without its declared base being
# checked (missing task_comments table, database lock). Query failure
# must be exit 2, never green. Here the db has the tasks table but no
# task_comments table, and the card declares a base.
d="$TMP/t26"
mkdir -p "$d"
make_origin "$d"
D=$(sha "$d/work" origin/main)
git -C "$d/work" worktree add -q -b "hermes/t_t26aaaaa-x" "$d/wt26" origin/main
python3 - "$d/db.sqlite" "$D" <<'PY'
import sqlite3, sys
db, dsha = sys.argv[1:3]
con = sqlite3.connect(db)
con.executescript("""
CREATE TABLE tasks (
    id TEXT PRIMARY KEY, title TEXT DEFAULT '', body TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'todo', workspace_kind TEXT NOT NULL DEFAULT 'scratch',
    workspace_path TEXT NOT NULL DEFAULT '', branch_name TEXT NOT NULL DEFAULT ''
);
""")
con.execute("INSERT INTO tasks (id, status, branch_name, workspace_path, workspace_kind, body) VALUES (?,?,?,?,?,?)",
            ("t_t26aaaaa", "running", "hermes/t_t26aaaaa-x", sys.argv[1].replace("db.sqlite", "wt26"), "worktree", "base: " + dsha))
con.commit()
PY
run_check "$d/db.sqlite"
has "named parent lookup for task t_t26aaaaa failed" && has "no such table" && [ "$RC" -eq 2 ]
ok=$?
assert T26 "failed parent lookup (missing table) is exit 2, not green" "$ok"

# --------------------------------------------------------------------- T27
# PR #48 review round 2: every caller runs db_query in a command
# substitution, so SQL_ERR never reached the caller's shell, and the
# sqlite error was captured rather than printed: a corrupt database
# produced "querying the board database failed: " with no detail. The
# error must reach stderr (2>&1 captures it here).
d="$TMP/t27"
mkdir -p "$d"
make_origin "$d"
head -c 512 /dev/urandom >"$d/db.sqlite"
run_check "$d/db.sqlite"
has "querying the board database failed" && has "not a database" && [ "$RC" -eq 2 ]
ok=$?
assert T27 "corrupt database: sqlite error detail visible, exit 2" "$ok"

# --------------------------------------------------------------------- T28
# PR #48 review round 2: a writable common dir with a hermes-owned
# mode-0755 refs/heads/<prefix> passed L39 although the worker cannot
# create the branch lock there. The test runs as the owner, so mode
# 0555 stands in for that shape.
d="$TMP/t28"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "hermes/t_t28aaaaa-x" "$d/wt28" origin/main
# the worktree's common dir is the clone's .git (worktree add ran there)
chmod 0555 "$d/work/.git/refs/heads/hermes"
make_db "$d/db.sqlite" "t_t28aaaaa" "running" "hermes/t_t28aaaaa-x" "$d/wt28" "worktree"
run_check "$d/db.sqlite"
has "L39 t_t28aaaaa git ref directory not writable by $me" && has "refs/heads/hermes" && [ "$RC" -eq 1 ]
ok=$?
assert T28 "unwritable branch ref directory (L39), exit 1" "$ok"
chmod 0755 "$d/work/.git/refs/heads/hermes"

# --------------------------------------------------------------------- T29
# PR #48 review round 2: an existing objects/<xx> fan-out directory not
# writable by the worker blocks loose objects whose hash starts with
# it, although the top-level objects dir passes.
d="$TMP/t29"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "hermes/t_t29bbbbb-x" "$d/wt29" origin/main
# the worktree's common dir is the clone's .git (worktree add ran there)
mkdir -p "$d/work/.git/objects/ab"
chmod 0555 "$d/work/.git/objects/ab"
make_db "$d/db.sqlite" "t_t29bbbbb" "running" "hermes/t_t29bbbbb-x" "$d/wt29" "worktree"
run_check "$d/db.sqlite"
has "git object fan-out directories not writable by $me" && has "objects/ab" && [ "$RC" -eq 1 ]
ok=$?
assert T29 "unwritable object fan-out directory (L39), exit 1" "$ok"
chmod 0755 "$d/work/.git/objects/ab"

# --------------------------------------------------------------------- T30
# PR #48 review round 2: a linked worktree's .git FILE is a read-only
# pointer to its gitdir; the worker does not need to modify it to
# commit. A hermes-owned mode-0644 pointer must not produce an L39
# finding when everything mutable is writable. (The test runs as the
# owner, so mode 0444 stands in for that shape.)
d="$TMP/t30"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "hermes/t_t30ccccc-x" "$d/wt30" origin/main
chmod 0444 "$d/wt30/.git"
make_db "$d/db.sqlite" "t_t30ccccc" "running" "hermes/t_t30ccccc-x" "$d/wt30" "worktree"
run_check "$d/db.sqlite"
hasnt "L39" && [ "$RC" -eq 0 ]
ok=$?
assert T30 "read-only .git pointer: no L39 finding, exit 0" "$ok"
chmod 0644 "$d/wt30/.git"

# --------------------------------------------------------------------- T31
# PR #48 review rounds 2/3: git status can execute worker-configured
# commands (core.fsmonitor, filter.<name>.clean) with the check user's
# privileges, so the stale scan runs no git status at all; a configured
# fsmonitor must never run. The fake hook appends to a marker; the marker
# must not exist, and the scan verdict must still be produced. The hook's
# shebang uses the absolute bash path: /usr/bin/env does not exist inside
# the Nix build sandbox, and a hook that cannot start would let this test
# pass vacuously (PR #48 review round 3) — so it is first proven runnable
# directly; if it cannot run here, the test is skipped, not passed.
d="$TMP/t31"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "nix-config/t_31aaaaaa-x" "$d/work/.worktrees/t_31aaaaaa" origin/main
marker="$d/fsmonitor-ran"
printf '#!%s\necho ran >> "%s"\n' "$BASH_BIN" "$marker" >"$d/fake-fsmonitor.sh"
chmod +x "$d/fake-fsmonitor.sh"
"$d/fake-fsmonitor.sh"
if [ ! -e "$marker" ]; then
	printf 'SKIP T31 (the generated hook could not run here; the fsmonitor path cannot be exercised)\n'
else
	rm -f "$marker"
	git -C "$d/work" config core.fsmonitor "$d/fake-fsmonitor.sh"
	make_db "$d/db.sqlite" "t_31aaaaaa" "done" "nix-config/t_31aaaaaa-x" "$d/work/.worktrees/t_31aaaaaa" "worktree"
	run_check "$d/db.sqlite" --repo "$d/work"
	[ ! -e "$marker" ] && has "t_31aaaaaa done branch=nix-config/t_31aaaaaa-x: FAIL" && [ "$RC" -eq 1 ]
	ok=$?
	assert T31 "stale scan runs no git status: core.fsmonitor never runs" "$ok"
fi

# --------------------------------------------------------------------- T32
# PR #48 review round 2 follow-up: the fan-out check must match the
# objects/<xx> directories only. objects/pack and objects/info are not
# fan-out directories and the worker never writes them (packs come from
# fetch/gc, run as the host user), so an unwritable objects/pack must not
# produce an L39 finding. (The test runs as the owner, so mode 0555
# stands in for the hermes-owned shape.)
d="$TMP/t32"
mkdir -p "$d"
make_origin "$d"
git -C "$d/work" worktree add -q -b "hermes/t_t32ddddd-x" "$d/wt32" origin/main
mkdir -p "$d/work/.git/objects/pack"
chmod 0555 "$d/work/.git/objects/pack"
make_db "$d/db.sqlite" "t_t32ddddd" "running" "hermes/t_t32ddddd-x" "$d/wt32" "worktree"
run_check "$d/db.sqlite"
hasnt "L39" && [ "$RC" -eq 0 ]
ok=$?
assert T32 "unwritable objects/pack: not a fan-out directory, no L39 finding, exit 0" "$ok"
chmod 0755 "$d/work/.git/objects/pack"

# --------------------------------------------------------------------- T33
# PR #48 review round 3: a failed card-status query in the stale pass
# emitted a note and skipped the worktree; with no other findings the
# script then exited 0 without knowing whether the worktree is stale. A
# db query failure must be exit 2, like every other one. The fake sqlite3
# below passes every query through except the per-worktree status query
# (the python3 fallback is blocked the same way), so the stale pass hits
# the failure path deterministically.
if command -v sqlite3 >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1; then
	d="$TMP/t33"
	mkdir -p "$d"
	make_origin "$d"
	git -C "$d/work" worktree add -q -b "nix-config/t_33aaaaaa-x" "$d/work/.worktrees/t_33aaaaaa" origin/main
	make_db "$d/db.sqlite" "t_33aaaaaa" "done" "nix-config/t_33aaaaaa-x" "$d/work/.worktrees/t_33aaaaaa" "worktree"
	real_sqlite3=$(command -v sqlite3)
	real_python3=$(command -v python3)
	fakebin="$TMP/t33bin"
	mkdir -p "$fakebin"
	t33_skip=0
	for t in bash git id stat find grep sed dirname basename; do
		p=$(command -v "$t") || {
			printf 'SKIP T33 (needed tool %s not on PATH)\n' "$t"
			t33_skip=1
			break
		}
		ln -s "$p" "$fakebin/$t"
	done
	if [ "$t33_skip" -eq 0 ]; then
		cat >"$fakebin/sqlite3" <<EOF
#!$BASH_BIN
for a in "\$@"; do
	case "\$a" in
	*"WHERE id ="*) exit 1 ;;
	esac
done
exec "$real_sqlite3" "\$@"
EOF
		cat >"$fakebin/python3" <<EOF
#!$BASH_BIN
for a in "\$@"; do
	case "\$a" in
	*"WHERE id ="*) exit 1 ;;
	esac
done
exec "$real_python3" "\$@"
EOF
		chmod +x "$fakebin/sqlite3" "$fakebin/python3"
		OUT=$(PATH="$fakebin" bash "$SCRIPT_DIR/worktree-integrity.sh" --db "$d/db.sqlite" --as "$me" --repo "$d/work" 2>&1)
		RC=$?
		has "cannot determine staleness" && has "sqlite query failed" && hasnt "stale-worktree verdict skipped" && hasnt "summary:" && [ "$RC" -eq 2 ]
		ok=$?
		assert T33 "failed card-status query in stale pass is exit 2, not green" "$ok"
	fi
else
	printf 'SKIP T33 (no sqlite3 CLI or python3 on PATH)\n'
fi

# --------------------------------------------------------------------- T34
# PR #48 review round 3: git status on a worker-writable repository can
# execute a worker-configured filter.<name>.clean command — verified with
# git 2.56.1: a tracked file changed to the SAME size with an mtime equal
# to its index entry (the "racily clean" shape) makes status compare
# contents, and the content comparison runs the clean filter (a plain
# append does not trigger it: the stat shortcut reports it dirty without
# reading). Under safe.directory='*' the repository's filter config
# applies, so the command would run with the check user's privileges. The
# stale scan runs no git status at all, so the configured filter must
# never run. As in T31, the generated script's shebang uses the absolute
# bash path and its runnability is proven before the assertion (skip, not
# vacuous pass, if it cannot run here).
d="$TMP/t34"
mkdir -p "$d"
make_origin "$d"
wt="$d/work/.worktrees/t_34aaaaaa"
git -C "$d/work" worktree add -q -b "nix-config/t_34aaaaaa-x" "$wt" origin/main
marker="$d/filter-ran"
printf '#!%s\necho ran >> "%s"\ncat\n' "$BASH_BIN" "$marker" >"$d/fake-clean-filter.sh"
chmod +x "$d/fake-clean-filter.sh"
printf 'base\n' >"$wt/file.txt"
printf '*.txt filter=test\n' >"$wt/.gitattributes"
git -C "$wt" add -A
git -C "$wt" -c user.name=t -c user.email=t@example.com commit -q -m "tracked file"
git -C "$d/work" config filter.test.clean "$d/fake-clean-filter.sh"
"$d/fake-clean-filter.sh" </dev/null
if [ ! -e "$marker" ]; then
	printf 'SKIP T34 (the generated filter could not run here; the filter path cannot be exercised)\n'
else
	rm -f "$marker"
	# Same-size change, mtime matched to the worktree's index: git status
	# must compare contents here, and a status run executes the filter.
	printf 'BASE\n' >"$wt/file.txt"
	touch -r "$(git -C "$wt" rev-parse --git-path index)" "$wt/file.txt"
	make_db "$d/db.sqlite" "t_34aaaaaa" "done" "nix-config/t_34aaaaaa-x" "$wt" "worktree"
	run_check "$d/db.sqlite" --repo "$d/work"
	[ ! -e "$marker" ] && has "L41 t_34aaaaaa" && [ "$RC" -eq 1 ]
	ok=$?
	assert T34 "stale scan runs no git status: filter.<name>.clean never runs" "$ok"
fi

# ------------------------------------------------------------------ summary
printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ] || exit 1
exit 0
