#!/usr/bin/env bash
# worktree-integrity.sh — read-only board check: card worktree state matches
# what the card assumes, before the worker commits.
#
# Why (applied-learning rows L31, L36, L39, L41 — one failure family):
#   L31 / PR #38 (t_19832ae3): the card's workspace had no .git, so git commands
#     ran against the main clone and the worker committed to the wrong location.
#   L36 / PR #43 (t_f164b78f): the dispatcher created the card's worktree branch
#     from the main checkout's HEAD, which carried unpushed commits, so the
#     branch was cut from a wrong base (git worktree add -b <b> <t> HEAD).
#   L39 / PR #44 (t_ce05b26a run 872): the workspace worktree was created by
#     hand as hermes and was not writable by the worker user (agent-worker):
#     dirs without group write, files 0644, gitdir/objects unwritable.
#   L41 / PR #46 (t_8762c27f runs 887-888): a completed review card's
#     worktree (.worktrees/t_2c4867c5) kept holding the branch a follow-up
#     card needed, so git worktree add refused and the card never spawned.
#
# Checks 1-5, for every active card with a worktree workspace
# (todo/ready/running):
#   1. L31  the workspace has a valid .git (file or dir) pointing at a real
#           repo; a missing .git that lets git fall through to an ancestor
#           repo is reported (the PR #38 shape).
#   2. branch  HEAD's branch matches the card's recorded branch_name; a
#           detached HEAD is reported. A branch_name that does not follow the
#           <prefix>/<task-id>-… convention is a note, not a finding (legacy
#           and continued branches legitimately differ).
#   3. L36  the branch base (merge-base with origin/main) exists and is an
#           ancestor of origin/main; if the card body or comments name a
#           parent commit ("base: <sha>", optionally "base: origin/main @
#           <sha>"), that commit must exist in the repo and be in the branch
#           history.
#   4. L36  the branch carries no unpushed main-checkout commit: no commit in
#           origin/main..<main checkout HEAD> may be an ancestor of the
#           branch. That is exactly the PR #43 contamination vector (the
#           dispatcher cuts new branches from the main checkout's HEAD).
#   5. L39  the workspace, the worktree's gitdir, the shared objects dir,
#           the branch's ref-directory hierarchy, the existing object
#           fan-out directories, the workspace's nested directories and the
#           workspace's files are writable by the user cards run as (--as,
#           default agent-worker), judged from ownership and mode bits only
#           — no test write is performed. A directory needs write AND
#           execute (search): without it the worker cannot enter it, so
#           cannot create or delete inside it. Reported for every active
#           card with a workspace, any workspace kind.
#   6. L41  stale worktrees — a second pass after the card loop: for every
#           repo (--repo, repeatable; else inferred from worktree workspaces
#           recorded in the board), each <repo>/.worktrees/<task-id> whose
#           card is done/archived (or missing from the board) and whose HEAD
#           still holds a branch is a finding: the branch cannot be checked
#           out again until that worktree is removed (the t_8762c27f shape).
#
# Output (board-checks conventions):
#   - one line per finding, starting with the family/row id (L31, L36, L39,
#     L41, branch, workspace, repo), then the card id;
#   - one verdict line per checked card: id, status, branch, base, commit
#     count, ok/FAIL (--quiet suppresses ok lines);
#   - one verdict line per scanned worktree: id, card status (or no-card),
#     branch held, ok/FAIL;
#   - notes (never affect the exit code) are prefixed "note ";
#   - exit 0 = no findings, 1 = findings, 2 = could not run (unreadable db,
#     missing sqlite3/python3, unknown --as user). A check that cannot run
#     must never report green.
#
# --known FILE: findings already looked at and accepted, one exact output
# line each (# comments and blank lines ignored). Add a line only with a
# reason in the card or retro that accepted it. With no --known, a known.txt
# next to the script is used automatically (board-checks convention).
# Suppressed findings are counted in the summary, never hidden silently.
#
# --repo REPO: scan REPO/.worktrees for stale worktrees (check 6).
# Repeatable. Without --repo, repos are inferred from the worktree
# workspaces recorded in the board; with neither, the stale-worktree pass
# is skipped with a note (it never fails silently green).
#
# Read-only: the database is opened with a mode=ro URI; every git command is
# a read (rev-parse, merge-base, rev-list, symbolic-ref, log). No content
# inspection runs: git status on a worker-writable repository can execute
# worker-configured filter.<name>.clean / filter.<name>.process /
# core.fsmonitor commands with the check user's privileges (PR #48 review
# round 3), and the L41 verdict only needs the branch name. Nothing is
# fetched, checked out, written or pushed. origin/main is used as the local
# ref stands — if the host has not fetched recently, that is the host's
# state, and the check reports what is on disk.
#
# Run on the host as the Hermes user (a worker sandbox cannot read kanban.db):
#   nix shell nixpkgs#sqlite -c ./worktree-integrity.sh --db ~/.hermes/kanban.db --repo /path/to/main/checkout
# (falls back to python3's sqlite3 module when the sqlite3 CLI is absent).

set -uo pipefail

VERSION="1.3 (2026-12-22)"
DB_PATH="${HERMES_KANBAN_DB:-$HOME/.hermes/kanban.db}"
KNOWN_FILE=""
REPOS=()
STATUSES="todo,ready,running"
AS_USER="agent-worker"
NO_WRITE_CHECK=0
QUIET=0

die() {
	printf 'worktree-integrity: %s\n' "$1" >&2
	exit 2
}

usage() {
	sed -n '2,80p' "$0" | sed 's/^# \{0,1\}//'
	exit "${1:-0}"
}

while [ $# -gt 0 ]; do
	case "$1" in
	--db)
		DB_PATH="${2:?--db needs a path}"
		shift 2
		;;
	--known)
		KNOWN_FILE="${2:?--known needs a path}"
		shift 2
		;;
	--repo)
		REPOS+=("${2:?--repo needs a path}")
		shift 2
		;;
	--statuses)
		STATUSES="${2:?--statuses needs a list}"
		shift 2
		;;
	--as)
		AS_USER="${2:?--as needs a user}"
		shift 2
		;;
	--no-write-check)
		NO_WRITE_CHECK=1
		shift
		;;
	--quiet)
		QUIET=1
		shift
		;;
	-h | --help) usage 0 ;;
	-V | --version)
		printf 'worktree-integrity.sh %s\n' "$VERSION"
		exit 0
		;;
	*) die "unknown argument: $1 (try --help)" ;;
	esac
done

[ -e "$DB_PATH" ] || die "database not found: $DB_PATH"
[ -r "$DB_PATH" ] || die "database not readable: $DB_PATH (run as the Hermes user; a worker sandbox cannot read kanban.db)"

# ---------------------------------------------------------------- target user
TARGET_UID=""
TARGET_GIDS=""
if [ "$NO_WRITE_CHECK" -eq 0 ]; then
	TARGET_UID=$(id -u "$AS_USER" 2>/dev/null) ||
		die "unknown --as user: $AS_USER"
	TARGET_GIDS=$(id -G "$AS_USER" 2>/dev/null)
fi

in_target_groups() {
	case " $TARGET_GIDS " in
	*" $1 "*) return 0 ;;
	esac
	return 1
}

# can_write <path> -> 0 target user can write, 1 cannot, 2 stat failed
can_write() {
	local st u g m t
	st=$(stat -c '%u %g %a %F' -- "$1" 2>/dev/null) || return 2
	read -r u g m t <<<"$st"
	m=$((8#$m))
	# A directory needs the execute (search) bit alongside write: without
	# it the target user cannot enter it, so cannot create or delete files
	# in it either (PR #48 review: a 0760 hermes-owned dir passed the
	# group-write-only test but was useless to the worker). Regular files
	# keep the write-only test.
	if [ "$u" = "$TARGET_UID" ]; then
		[ $((m & 0200)) -ne 0 ] || return 1
		[ "$t" != directory ] || [ $((m & 0100)) -ne 0 ] || return 1
	elif in_target_groups "$g"; then
		[ $((m & 0020)) -ne 0 ] || return 1
		[ "$t" != directory ] || [ $((m & 0010)) -ne 0 ] || return 1
	else
		[ $((m & 0002)) -ne 0 ] || return 1
		[ "$t" != directory ] || [ $((m & 0001)) -ne 0 ] || return 1
	fi
	return 0
}

# ------------------------------------------------------------------- sqlite
HAVE_SQLITE3=0
command -v sqlite3 >/dev/null 2>&1 && HAVE_SQLITE3=1
HAVE_PY3=0
command -v python3 >/dev/null 2>&1 && HAVE_PY3=1
[ "$HAVE_SQLITE3" -eq 1 ] || [ "$HAVE_PY3" -eq 1 ] ||
	die "neither sqlite3 nor python3 found; install one (nix shell nixpkgs#sqlite)"

SQL_ERR=""
# Field separator for the sqlite3 CLI: the real 0x1f byte. It must not be
# written ".separator $'\x1f'" — ANSI-C quoting does not expand inside
# double quotes, so sqlite3 received the literal text $'\x1f' as separator,
# no field ever split on IFS=$'\x1f', and every card looked invisible
# (0 checked, exit 0 — the live-board bug found 2026-12-21). printf emits
# the byte; command substitution keeps it (it only strips trailing newlines).
SEP=$(printf '\x1f')
db_query() { # db_query <sql> -> stdout; on failure prints the sqlite error
	# to stderr (every caller runs db_query in a command
	# substitution, so SQL_ERR never reaches their shell) and
	# returns 1
	local sql="$1" out rc
	if [ "$HAVE_SQLITE3" -eq 1 ]; then
		out=$(sqlite3 -batch -cmd ".separator $SEP" "file:$DB_PATH?mode=ro" "$sql" 2>&1)
		rc=$?
		if [ $rc -eq 0 ]; then
			printf '%s\n' "$out"
			SQL_ERR=""
			return 0
		fi
		SQL_ERR="$out"
	else
		SQL_ERR="sqlite3 CLI not available"
	fi
	if [ "$HAVE_PY3" -eq 1 ]; then
		out=$(
			python3 - "$DB_PATH" "$sql" <<'PY' 2>&1
import sqlite3, sys
db, sql = sys.argv[1], sys.argv[2]
try:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    for row in con.execute(sql):
        sys.stdout.write("\x1f".join("" if v is None else str(v) for v in row) + "\n")
except Exception as e:  # noqa: BLE001
    sys.stderr.write(f"{e}\n")
    sys.exit(1)
PY
		)
		rc=$?
		if [ $rc -eq 0 ]; then
			printf '%s\n' "$out"
			SQL_ERR=""
			return 0
		fi
		SQL_ERR="$SQL_ERR; python3: $out"
	fi
	# Emit the accumulated error before failing: callers run db_query in a
	# command substitution, so SQL_ERR dies in the subshell, and the sqlite
	# error is captured rather than printed. Without this a corrupt database
	# or a missing table produces an empty "failed: " detail in the watch
	# alert (PR #48 review round 2).
	printf 'worktree-integrity: sqlite query failed: %s\n' "$SQL_ERR" >&2
	return 1
}

# ------------------------------------------------------------------ findings
FINDINGS=()
NOTES=()
KNOWN_COUNT=0

emit_finding() { # emit_finding <line>  (already family-prefixed)
	local line="$1"
	if [ -n "$KNOWN_FILE" ] && grep -qxF -- "$line" "$KNOWN_FILE" 2>/dev/null; then
		KNOWN_COUNT=$((KNOWN_COUNT + 1))
		return 0
	fi
	FINDINGS+=("$line")
	printf '%s\n' "$line"
}

emit_note() {
	NOTES+=("$1")
	printf 'note %s\n' "$1"
}

# known file: --known wins; otherwise a known.txt next to the script is the
# board-checks convention and is picked up automatically.
if [ -z "$KNOWN_FILE" ]; then
	SELF_DIR=$(cd "$(dirname "$0")" && pwd)
	[ -f "$SELF_DIR/known.txt" ] && KNOWN_FILE="$SELF_DIR/known.txt"
fi
if [ -n "$KNOWN_FILE" ]; then
	[ -f "$KNOWN_FILE" ] || die "--known file not found: $KNOWN_FILE"
	[ -r "$KNOWN_FILE" ] || die "--known file not readable: $KNOWN_FILE"
fi

# ------------------------------------------------------------ status list SQL
SQL_STATUSES=""
IFS=',' read -ra STATUS_ARR <<<"$STATUSES"
for s in "${STATUS_ARR[@]}"; do
	s="${s//[[:space:]]/}"
	[ -n "$s" ] || continue
	case "$s" in
	*[!A-Za-z0-9_]*) die "invalid status in --statuses: $s" ;;
	esac
	SQL_STATUSES+="'$s',"
done
SQL_STATUSES="${SQL_STATUSES%,}"
[ -n "$SQL_STATUSES" ] || die "--statuses is empty"

CARDS_SQL="SELECT id, status, COALESCE(branch_name,''), COALESCE(workspace_path,''), COALESCE(workspace_kind,''), replace(COALESCE(title,''), char(10), ' ') FROM tasks WHERE status IN ($SQL_STATUSES) ORDER BY id"
CARDS=$(db_query "$CARDS_SQL") || die "querying the board database failed (sqlite error above)"

# ------------------------------------------------------------- repo-level cache
declare -A REPO_ORIGIN REPO_MAIN REPO_UNPUSHED
repo_init() { # repo_init <worktree-path>; echoes common dir
	local ws="$1" common
	common=$(git -c safe.directory='*' -C "$ws" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) ||
		return 1
	printf '%s\n' "$common"
}

unpushed_list() { # unpushed_list <main-checkout-dir> -> shas, one per line
	# Commits the main checkout carries that origin/main does not: the
	# contamination source for branches the dispatcher cuts from HEAD.
	local main="$1"
	git -c safe.directory='*' -C "$main" rev-list origin/main..HEAD 2>/dev/null
}

# ---------------------------------------------------------------- named parent
NP_RESULT=""
named_parent() { # named_parent <task-id> -> sets NP_RESULT to the sha or ""
	NP_RESULT=""
	local id="$1" text shas n
	case "$id" in
	*[!A-Za-z0-9_]*) return 0 ;; # id not SQL-safe; skip rather than inject
	esac
	# A failed lookup must not read as "no parent": a missing table or a
	# database lock would otherwise let the card pass without its declared
	# base being checked (PR #48 review round 2). Query failure is exit 2.
	text=$(db_query "SELECT COALESCE(t.body,'') || char(10) || COALESCE((SELECT group_concat(c.body, char(10)) FROM task_comments c WHERE c.task_id = t.id), '') FROM tasks t WHERE t.id = '$id'") ||
		die "named parent lookup for task $id failed"
	shas=$(printf '%s\n' "$text" |
		grep -oiE '(^|[[:space:]])base:[[:space:]]*(\*{0,2})(origin/main[[:space:]]*@[[:space:]]*)?(\*{0,2})[0-9a-f]{7,40}' |
		grep -oiE '[0-9a-f]{7,40}$' | sort -u)
	n=$(printf '%s\n' "$shas" | grep -c . || true)
	if [ "$n" = "1" ]; then
		NP_RESULT=$shas
	elif [ "$n" -gt 1 ]; then
		emit_note "$id named parent is ambiguous ($(printf '%s\n' "$shas" | tr '\n' ' ')); base check skipped"
	fi
}

# ------------------------------------------------------------------- L39 check
write_access_check() { # write_access_check <task-id> <ws-path> <is-worktree> [<branch>]
	local id="$1" ws="$2" is_wt="$3"
	local bad=0 file_bad=0 file_total=0 examples=""
	local dir_bad=0 dir_total=0 dexamples=""

	_wac_path() { # _wac_path <path> <what>
		can_write "$1" || {
			local rc=$?
			if [ $rc -eq 2 ]; then
				emit_finding "L39 $id $2 not statable: $1"
			else
				emit_finding "L39 $id $2 not writable by $AS_USER: $1 ($(stat -c '%U:%G %a' -- "$1" 2>/dev/null || echo '?'))"
			fi
			bad=1
		}
	}

	_wac_path "$ws" "workspace"
	if [ "$is_wt" = "1" ]; then
		local gitdir common
		gitdir=$(git -c safe.directory='*' -C "$ws" rev-parse --absolute-git-dir 2>/dev/null) ||
			gitdir=""
		[ -n "$gitdir" ] && _wac_path "$gitdir" "gitdir"
		common=$(git -c safe.directory='*' -C "$ws" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) ||
			common=""
		if [ -n "$common" ]; then
			_wac_path "$common" "git common dir"
			_wac_path "$common/objects" "git objects dir"
			# Branch ref-directory hierarchy (PR #48 review round 2):
			# committing writes <ref>.lock in the branch ref's
			# directory, so a writable parent with a hermes-owned
			# mode-0755 child under refs/heads passes the checks above
			# but blocks the branch lock. Every existing directory
			# from refs/heads down to the ref is checked; a missing
			# level is creatable exactly when the nearest existing
			# ancestor (the last level checked) is writable. Like the
			# object files, the ref FILE itself need not be writable —
			# the lock replaces it.
			local dname refdir comp
			if [ -n "${4:-}" ]; then
				dname=$(dirname "$4")
				refdir="$common/refs/heads"
				[ -d "$refdir" ] && _wac_path "$refdir" "git ref directory"
				if [ "$dname" != "." ]; then
					while IFS= read -r comp; do
						refdir="$refdir/$comp"
						[ -d "$refdir" ] || break
						_wac_path "$refdir" "git ref directory"
					done < <(printf '%s\n' "$dname" | tr '/' '\n')
				fi
			fi
			# Existing object fan-out directories (PR #48 review
			# round 2): a loose object goes into objects/<xx>/, so a
			# hermes-owned mode-0755 fan-out directory blocks objects
			# whose hash starts with it. Only the <xx> fan-out
			# directories are matched: objects/pack and objects/info
			# are not fan-out directories and the worker never writes
			# them (packs come from fetch/gc, which run as the host
			# user), so flagging them would be a false positive. The
			# object files themselves are immutable and need not be
			# writable; missing fan-out directories are creatable
			# because objects/ was checked above. Aggregated like the
			# workspace file count: a hand-made gitdir fails every
			# fan-out directory at once.
			local od od_bad=0 od_total=0 odex=""
			while IFS= read -r od; do
				od_total=$((od_total + 1))
				if ! can_write "$od"; then
					od_bad=$((od_bad + 1))
					if [ "$od_bad" -le 3 ]; then
						odex+=" $(stat -c '%U:%G %a' -- "$od" 2>/dev/null || echo '?') $od;"
					fi
				fi
			done < <(find "$common/objects" -mindepth 1 -maxdepth 1 -type d -name '[0-9a-f][0-9a-f]' 2>/dev/null)
			if [ "$od_bad" -gt 0 ]; then
				emit_finding "L39 $id $od_bad of $od_total git object fan-out directories not writable by $AS_USER:$odex"
				bad=1
			fi
		fi
	fi

	# File-level writability (the PR #44 shape included 0644 hermes-owned
	# files): aggregate count with examples, one finding per card. The .git
	# entry of a linked worktree is a read-only POINTER file to its gitdir;
	# the worker does not need to modify it to commit (PR #48 review round
	# 2), so it is excluded alongside its contents.
	while IFS= read -r -d '' f; do
		file_total=$((file_total + 1))
		if ! can_write "$f"; then
			file_bad=$((file_bad + 1))
			if [ "$file_bad" -le 3 ]; then
				examples+=" $(stat -c '%U:%G %a' -- "$f" 2>/dev/null || echo '?') $f;"
			fi
		fi
	done < <(find "$ws" -type f -not -path "$ws/.git" -not -path "$ws/.git/*" -print0 2>/dev/null)
	if [ "$file_bad" -gt 0 ]; then
		emit_finding "L39 $id $file_bad of $file_total workspace files not writable by $AS_USER:$examples"
		bad=1
	fi
	# Nested directory writability (PR #48 review): a file inside a
	# directory the worker cannot write cannot be created or deleted there
	# even when the file itself is writable, so directories are counted
	# too — separately from the file-only count. The workspace root is
	# already checked above (-mindepth 1), and .git is covered by the
	# gitdir checks above.
	while IFS= read -r -d '' dd; do
		dir_total=$((dir_total + 1))
		if ! can_write "$dd"; then
			dir_bad=$((dir_bad + 1))
			if [ "$dir_bad" -le 3 ]; then
				dexamples+=" $(stat -c '%U:%G %a' -- "$dd" 2>/dev/null || echo '?') $dd;"
			fi
		fi
	done < <(find "$ws" -mindepth 1 -type d -not -path "$ws/.git" -not -path "$ws/.git/*" -print0 2>/dev/null)
	if [ "$dir_bad" -gt 0 ]; then
		emit_finding "L39 $id $dir_bad of $dir_total workspace directories not writable by $AS_USER (directory write needs write+execute):$dexamples"
		bad=1
	fi
	return $bad
}

# ------------------------------------------------------- stale worktrees (L41)
# The board never removes a card's worktree when the card completes. The
# holding worktree keeps its branch checked out, so any follow-up card that
# needs that branch deadlocks at spawn: git worktree add refuses to check
# out a branch already checked out elsewhere (t_8762c27f, runs 887-888,
# 2026-12-21; recovered by t_a9bd889c removing .worktrees/t_2c4867c5).
# This pass is read-only: rev-parse and symbolic-ref. No git status: on a
# worker-writable repository it can run worker-configured filter/fsmonitor
# commands as the check user (PR #48 review round 3).

STALE_STATUSES=('done' 'archived')
STALE_DIRS=0

is_task_id() { # is_task_id <name> -> 0 when the name looks like a kanban task id
	case "$1" in
	t_*)
		case "${1#t_}" in
		'' | *[!0-9a-f]*) return 1 ;;
		*) return 0 ;;
		esac
		;;
	*) return 1 ;;
	esac
}

is_stale_status() { # is_stale_status <status> -> 0 when the card is finished
	local s
	for s in "${STALE_STATUSES[@]}"; do
		[ "$1" = "$s" ] && return 0
	done
	return 1
}

# scan_worktree_dir <path> <task-id> — verdict for one .worktrees/<task-id>.
scan_worktree_dir() {
	local p="$1" name="$2" br st st_desc rc verdict
	# A plain directory under .worktrees has no local .git entry; git
	# resolves the PARENT checkout from it, and the verdict would then
	# report the parent's branch as held here — a false L41 with an
	# invalid removal recommendation (PR #48 review). Require the local
	# .git entry first, as the active-card check does.
	if [ ! -e "$p/.git" ] || ! git -c safe.directory='*' -C "$p" rev-parse --git-dir >/dev/null 2>&1; then
		emit_note "$name directory under .worktrees is not a git worktree: $p"
		return 0
	fi
	STALE_DIRS=$((STALE_DIRS + 1))
	br=$(git -c safe.directory='*' -C "$p" symbolic-ref --short HEAD 2>/dev/null) || br=""
	st=$(db_query "SELECT COALESCE(status, '') FROM tasks WHERE id = '$name'")
	rc=$?
	if [ $rc -ne 0 ]; then
		# A failed status query must not read as "not stale": the
		# worktree's staleness is unknown, and a check that cannot run
		# must never report green. Exit 2, like every other db query
		# failure (PR #48 review round 3).
		die "card status query for $name failed (sqlite error above); cannot determine staleness"
	fi
	if [ -z "$st" ]; then
		st_desc="no-card"
	else
		st_desc="$st"
	fi
	# No content inspection (PR #48 review round 3): git status on a
	# worker-writable repository can run worker-configured
	# filter.<name>.clean / filter.<name>.process / core.fsmonitor
	# commands with the check user's privileges — safe.directory='*'
	# makes the repository config apply, and round 2's
	# core.fsmonitor=false closed only that one config key. The L41
	# verdict only needs the branch name, so no git status runs.
	verdict="ok"
	if [ -n "$br" ] && { is_stale_status "$st_desc" || [ "$st_desc" = "no-card" ]; }; then
		emit_finding "L41 $name stale worktree still holds branch $br: $p (card $st_desc) — remove with 'git worktree remove $p' once no card needs the branch"
		verdict="FAIL"
	elif [ -z "$br" ] && { is_stale_status "$st_desc" || [ "$st_desc" = "no-card" ]; }; then
		emit_note "$name card $st_desc but HEAD is detached: no branch held, no stale-worktree finding"
	fi
	if [ "$verdict" = "FAIL" ] || [ "$QUIET" -eq 0 ]; then
		printf '%s %s branch=%s: %s\n' "$name" "$st_desc" "${br:--}" "$verdict"
	fi
	return 0
}

# ------------------------------------------------------------------ main loop
CHECKED=0
SKIPPED=0
BRANCH=""
WS=""
KIND=""

while IFS=$'\x1f' read -r id status branch ws kind _; do
	[ -n "$id" ] || continue
	BRANCH="$branch"
	WS="$ws"
	KIND="$kind"

	if [ "$KIND" != "worktree" ]; then
		# L39 applies to every active card with a workspace, any kind.
		if [ -n "$WS" ] && [ "$NO_WRITE_CHECK" -eq 0 ]; then
			if [ -d "$WS" ]; then
				write_access_check "$id" "$WS" 0 || true
			else
				emit_finding "workspace $id workspace missing: $WS"
			fi
		fi
		continue
	fi

	if [ -z "$WS" ]; then
		emit_note "$id $status worktree card with no workspace_path recorded (not materialized yet)"
		SKIPPED=$((SKIPPED + 1))
		continue
	fi

	if [ ! -e "$WS" ]; then
		if [ "$status" = "running" ]; then
			emit_finding "workspace $id workspace missing: running card's workspace $WS does not exist"
			CHECKED=$((CHECKED + 1))
		else
			emit_note "$id $status workspace not yet materialized: $WS"
			SKIPPED=$((SKIPPED + 1))
		fi
		continue
	fi

	# -- check 1: .git integrity (L31) --------------------------------------
	if [ ! -e "$WS/.git" ]; then
		if toplevel=$(git -c safe.directory='*' -C "$WS" rev-parse --show-toplevel 2>/dev/null); then
			if [ "$toplevel" != "$WS" ]; then
				emit_finding "L31 $id workspace has no .git; git resolves to ancestor repo $toplevel (PR #38 shape)"
			else
				emit_finding "L31 $id workspace has no .git but git treats it as a repo root"
			fi
		else
			emit_finding "L31 $id workspace has no .git and is not inside any git repo (PR #38 shape)"
		fi
		# L39 still applies to the directory itself.
		if [ "$NO_WRITE_CHECK" -eq 0 ]; then
			write_access_check "$id" "$WS" 0 || true
		fi
		CHECKED=$((CHECKED + 1))
		printf '%s %s branch=? base=? +? commits: FAIL\n' "$id" "$status"
		continue
	fi
	if ! git -c safe.directory='*' -C "$WS" rev-parse --git-dir >/dev/null 2>&1; then
		emit_finding "L31 $id workspace .git is broken: git cannot open a repository in $WS"
		if [ "$NO_WRITE_CHECK" -eq 0 ]; then
			write_access_check "$id" "$WS" 0 || true
		fi
		CHECKED=$((CHECKED + 1))
		printf '%s %s branch=? base=? +? commits: FAIL\n' "$id" "$status"
		continue
	fi

	# -- repo-level facts (cached per common dir) ----------------------------
	COMMON=$(repo_init "$WS") || COMMON=""
	if [ -z "$COMMON" ]; then
		emit_finding "repo $id cannot resolve the repository's common dir from $WS"
		CHECKED=$((CHECKED + 1))
		printf '%s %s branch=? base=? +? commits: FAIL\n' "$id" "$status"
		continue
	fi
	if [ -z "${REPO_ORIGIN[$COMMON]+x}" ]; then
		if git -c safe.directory='*' -C "$WS" rev-parse --verify --quiet 'origin/main^{commit}' >/dev/null; then
			REPO_ORIGIN[$COMMON]=1
		else
			REPO_ORIGIN[$COMMON]=0
		fi
		MAIN_DIR=$(dirname "$COMMON")
		if git -c safe.directory='*' -C "$MAIN_DIR" rev-parse --verify --quiet HEAD >/dev/null; then
			REPO_MAIN[$COMMON]="$MAIN_DIR"
			REPO_UNPUSHED[$COMMON]="$(unpushed_list "$MAIN_DIR")"
		else
			REPO_MAIN[$COMMON]=""
			REPO_UNPUSHED[$COMMON]=""
			emit_note "$id main checkout $MAIN_DIR has no HEAD (bare or broken); unpushed-commit check skipped"
		fi
	fi
	if [ "${REPO_ORIGIN[$COMMON]}" != "1" ]; then
		emit_finding "repo $id no origin/main ref in this repository; base checks cannot run"
		CHECKED=$((CHECKED + 1))
		printf '%s %s branch=? base=? +? commits: FAIL\n' "$id" "$status"
		continue
	fi

	# -- check 2: branch matches the card ------------------------------------
	BRANCH_NAME=$(git -c safe.directory='*' -C "$WS" symbolic-ref --short HEAD 2>/dev/null) || BRANCH_NAME=""
	HEAD_SHA=$(git -c safe.directory='*' -C "$WS" rev-parse --short HEAD 2>/dev/null) || HEAD_SHA="?"
	if [ -z "$BRANCH" ]; then
		emit_finding "branch $id workspace exists but the board records no branch_name"
	elif [ -z "$BRANCH_NAME" ]; then
		emit_finding "branch $id HEAD is detached at $HEAD_SHA; board expects $BRANCH"
	elif [ "$BRANCH_NAME" != "$BRANCH" ]; then
		emit_finding "branch $id workspace is on '$BRANCH_NAME'; board expects '$BRANCH'"
	fi
	case "$BRANCH" in
	*[!A-Za-z0-9/_.-]*) ;; # nothing to say
	*)
		case "$BRANCH" in
		*"/$id" | *"/$id-"*) ;;
		wt/"$id") ;;
		"") ;;
		*) [ -n "$BRANCH" ] && emit_note "$id branch_name '$BRANCH' does not follow the <prefix>/$id-… convention (legacy or continued branch?)" ;;
		esac
		;;
	esac

	# -- check 3: base (L36) --------------------------------------------------
	BASE=$(git -c safe.directory='*' -C "$WS" merge-base HEAD origin/main 2>/dev/null) || BASE=""
	BASE_LINES=$(printf '%s\n' "$BASE" | grep -c . || true)
	if [ "$BASE_LINES" = "0" ]; then
		emit_finding "L36 $id branch and origin/main share no common ancestor (unrelated histories)"
		BASE8="-"
	else
		BASE8=${BASE%%$'\n'*}
		BASE8=${BASE8:0:8}
		if [ "$BASE_LINES" -gt 1 ]; then
			emit_note "$id multiple merge bases with origin/main; using ${BASE8}"
		fi
		if ! git -c safe.directory='*' -C "$WS" merge-base --is-ancestor "$BASE" origin/main 2>/dev/null; then
			emit_finding "L36 $id branch base $BASE8 is not an ancestor of origin/main"
		fi
		named_parent "$id"
		PARENT="$NP_RESULT"
		if [ -n "$PARENT" ]; then
			if ! git -c safe.directory='*' -C "$WS" rev-parse --verify --quiet "$PARENT^{commit}" >/dev/null; then
				emit_finding "L36 $id named parent $PARENT does not exist in this repository"
			elif ! git -c safe.directory='*' -C "$WS" merge-base --is-ancestor "$PARENT" HEAD 2>/dev/null; then
				emit_finding "L36 $id named parent ${PARENT:0:8} is not in the branch history (branch was cut from somewhere else)"
			fi
		fi
	fi

	# -- check 4: unpushed main-checkout commits on the branch (L36) ---------
	N_UNIQUE=$(git -c safe.directory='*' -C "$WS" rev-list --count origin/main..HEAD 2>/dev/null) || N_UNIQUE="?"
	if [ -n "${REPO_MAIN[$COMMON]}" ]; then
		CONTAM=""
		N_CONTAM=0
		while IFS= read -r u; do
			[ -n "$u" ] || continue
			if git -c safe.directory='*' -C "$WS" merge-base --is-ancestor "$u" HEAD 2>/dev/null; then
				N_CONTAM=$((N_CONTAM + 1))
				if [ "$N_CONTAM" -le 5 ]; then
					SUBJ=$(git -c safe.directory='*' -c log.showSignature=false -C "$WS" log -1 --format=%s "$u" 2>/dev/null) || SUBJ=""
					CONTAM+=" ${u:0:8} '$SUBJ';"
				fi
			fi
		done <<<"${REPO_UNPUSHED[$COMMON]}"
		if [ "$N_CONTAM" -gt 0 ]; then
			MORE=""
			[ "$N_CONTAM" -gt 5 ] && MORE=" (+$((N_CONTAM - 5)) more)"
			emit_finding "L36 $id branch carries $N_CONTAM unpushed main-checkout commit(s) — base came from a dirty main checkout (PR #43 shape):$CONTAM$MORE"
		fi
	fi

	# -- check 5: write access (L39) ------------------------------------------
	if [ "$NO_WRITE_CHECK" -eq 0 ]; then
		write_access_check "$id" "$WS" 1 "${BRANCH_NAME:-}" || true
	fi

	# -- verdict ---------------------------------------------------------------
	CHECKED=$((CHECKED + 1))
	# verdict reflects findings raised for THIS card only
	CARD_FINDINGS=0
	for f in "${FINDINGS[@]:-}"; do
		case "$f" in
		L31*" $id "* | L36*" $id "* | L39*" $id "* | branch*" $id "* | workspace*" $id "* | repo*" $id "*) CARD_FINDINGS=$((CARD_FINDINGS + 1)) ;;
		esac
	done
	if [ "$CARD_FINDINGS" -gt 0 ]; then
		printf '%s %s branch=%s base=%s +%s commits: FAIL\n' "$id" "$status" "${BRANCH_NAME:-DETACHED@$HEAD_SHA}" "${BASE8:--}" "${N_UNIQUE:-?}"
	elif [ "$QUIET" -eq 0 ]; then
		printf '%s %s branch=%s base=%s +%s commits: ok\n' "$id" "$status" "${BRANCH_NAME:-DETACHED@$HEAD_SHA}" "${BASE8:--}" "${N_UNIQUE:-?}"
	fi
done <<<"$CARDS"

# ------------------------------------------------- stale-worktree pass (L41)
# Repos to scan: explicit --repo wins; else infer from the worktree
# workspaces recorded in the board (any status — a done card's recorded
# workspace still names the repo).
declare -a SCAN_REPOS=()
if [ "${#REPOS[@]}" -gt 0 ]; then
	for r in "${REPOS[@]}"; do
		[ -d "$r" ] || die "--repo is not a directory: $r"
		dup=0
		for s in "${SCAN_REPOS[@]}"; do
			[ "$s" = "$r" ] && dup=1
		done
		[ "$dup" -eq 0 ] && SCAN_REPOS+=("$r")
	done
else
	WT_PATHS=$(db_query "SELECT DISTINCT COALESCE(workspace_path, '') FROM tasks WHERE workspace_kind = 'worktree' AND COALESCE(workspace_path, '') != '' ORDER BY workspace_path") ||
		die "querying the board database failed (sqlite error above)"
	while IFS= read -r wp; do
		[ -n "$wp" ] || continue
		[ -e "$wp" ] || continue
		c=$(git -c safe.directory='*' -C "$wp" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || continue
		r=$(dirname "$c")
		dup=0
		for s in "${SCAN_REPOS[@]}"; do
			[ "$s" = "$r" ] && dup=1
		done
		[ "$dup" -eq 0 ] && SCAN_REPOS+=("$r")
	done <<<"$WT_PATHS"
fi

F_BEFORE=${#FINDINGS[@]}
K_BEFORE=$KNOWN_COUNT
STALE_REPOS=${#SCAN_REPOS[@]}
if [ "$STALE_REPOS" -eq 0 ]; then
	emit_note "stale-worktree check skipped: no --repo given and no worktree workspace recorded in the board"
else
	for r in "${SCAN_REPOS[@]}"; do
		if [ ! -d "$r/.worktrees" ]; then
			emit_note "no .worktrees directory in $r"
			continue
		fi
		shopt -s nullglob
		for p in "$r/.worktrees"/*/; do
			p="${p%/}"
			name=$(basename "$p")
			is_task_id "$name" || continue
			scan_worktree_dir "$p" "$name"
		done
		shopt -u nullglob
	done
fi
STALE_RAISED=$((${#FINDINGS[@]} - F_BEFORE))
STALE_SUPPRESSED=$((KNOWN_COUNT - K_BEFORE))

# ------------------------------------------------------------------- summary
printf 'summary: checked %d active worktree card(s), %d skipped (no workspace yet), %d finding(s), %d suppressed as known\n' \
	"$CHECKED" "$SKIPPED" "${#FINDINGS[@]}" "$KNOWN_COUNT"
printf 'summary: stale-worktrees: %d repo(s), %d worktree(s), %d finding(s), %d suppressed as known\n' \
	"$STALE_REPOS" "$STALE_DIRS" "$STALE_RAISED" "$STALE_SUPPRESSED"

if [ "${#FINDINGS[@]}" -gt 0 ]; then
	exit 1
fi
exit 0
