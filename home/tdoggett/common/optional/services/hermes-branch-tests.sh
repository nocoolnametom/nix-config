#!/usr/bin/env bash
# hermes-branch-tests - run the offline tests next to what a branch changes.
#
# git_publish (hermes-git-publish.nix) pipes this to the worker before every
# push: `bash -s -- REPO TIP BASE`. It runs on the worker, so the tests get
# the worker's limits (no network, no secrets).
#
# The tests are the *.test.py and test_*.py files in every directory the
# branch changes a file in (AGENTS.md: a test lives next to the code it
# tests), taken from TIP. Each runs with python3 from a clean export of TIP
# (git archive, so uncommitted files don't count), with a neutral git
# identity and config. A test that fails on TIP is run again on the merge
# base: if it fails there too, the failure was already there and is only
# reported.
#
# Before the tests, every changed *.py and *.sh file must parse at TIP
# (python3's ast, bash -n): a worktree made before the repo's parse hook
# existed commits without it (2026-12-19: PR #36 committed a file full of
# literal "\n" twice). A file that doesn't parse counts as a failure.
#
# Each test gets HERMES_BRANCH_TEST_TIMEOUT seconds (120) and all of them
# HERMES_BRANCH_TEST_BUDGET (360): git_publish's plugin allows the whole
# publish 600. Tests left when the budget is spent are reported, not run.
#
# Exit 0: nothing to run, or no new failure. 1: a test fails on TIP that
# passes on the merge base (or is new), or a changed file doesn't parse.
# 3: the tests could not be run.
# The last line of the output is a one-line summary.
set -uo pipefail

[ $# -eq 3 ] || {
	echo "usage: hermes-branch-tests REPO TIP BASE" >&2
	exit 3
}
repo=$1 tip=$2 base=$3
timeout_s=${HERMES_BRANCH_TEST_TIMEOUT:-120}
budget_s=${HERMES_BRANCH_TEST_BUDGET:-360}

g() { git -C "$repo" "$@"; }
mb=$(g merge-base "$base" "$tip" 2>/dev/null) || {
	echo "Tests: could not find the merge base of $tip and $base"
	exit 3
}

declare -A dirs=()
changed=()
while IFS= read -r f; do
	[ -n "$f" ] || continue
	dirs[$(dirname "$f")]=1
	changed+=("$f")
done < <(g diff --name-only "$mb" "$tip")

tests=()
for d in "${!dirs[@]}"; do
	while IFS= read -r t; do
		case ${t##*/} in
		test_*.py | *.test.py) tests+=("$t") ;;
		esac
	done < <(g ls-tree --name-only "$tip" -- "$d/")
done

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export_tree() { # $1 = rev, $2 = dir
	mkdir -p "$2" && g archive "$1" | tar -x -C "$2"
}
export_tree "$tip" "$work/tip" || {
	echo "Tests: could not export $tip"
	exit 3
}

unparsed=0
for f in "${changed[@]}"; do
	[ -f "$work/tip/$f" ] || continue # deleted by the branch
	case $f in
	*.py) out=$(python3 -c 'import ast, sys; ast.parse(open(sys.argv[1], "rb").read(), sys.argv[1])' "$work/tip/$f" 2>&1) ;;
	*.sh) out=$(bash -n "$work/tip/$f" 2>&1) ;;
	*) continue ;;
	esac || {
		echo "DOES NOT PARSE $f"
		tail -n 5 <<<"${out//$work\/tip\//}" | sed 's/^/    /'
		unparsed=$((unparsed + 1))
	}
done

if [ ${#tests[@]} -eq 0 ]; then
	if [ $unparsed -gt 0 ]; then
		echo "Tests: none next to the changed files, $unparsed file(s) DO NOT PARSE"
		exit 1
	fi
	echo "Tests: none next to the changed files"
	exit 0
fi
mapfile -t tests < <(printf '%s\n' "${tests[@]}" | sort -u)

# Tests make their own scratch repos: don't let the worker's git config
# (signing, hooks, identity) leak into them. Only for the tests: g() needs that
# config, whose safe.directory lets the worker read a clone it doesn't own.
test_git_env=(
	GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
	GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.invalid
	GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.invalid
)

run_test() { # $1 = tree, $2 = test path, $3 = log
	(cd "$1" && env "${test_git_env[@]}" timeout "$timeout_s" python3 "$2") >"$3" 2>&1
}

passed=0 preexisting=0 failed=0 skipped=0
base_ready=false
SECONDS=0
for t in "${tests[@]}"; do
	if [ "$SECONDS" -ge "$budget_s" ]; then
		echo "NOT RUN $t (time budget of ${budget_s}s spent)"
		skipped=$((skipped + 1))
		continue
	fi
	log=$work/log
	if run_test "$work/tip" "$t" "$log"; then
		echo "PASS $t"
		passed=$((passed + 1))
		continue
	fi
	if g cat-file -e "$mb:$t" 2>/dev/null; then
		if ! $base_ready; then
			export_tree "$mb" "$work/base" || {
				echo "Tests: could not export the merge base $mb"
				exit 3
			}
			base_ready=true
		fi
		if ! run_test "$work/base" "$t" "$work/base.log"; then
			echo "ALREADY FAILING $t (fails on the merge base ${mb:0:8} too; not counted)"
			preexisting=$((preexisting + 1))
			continue
		fi
	fi
	echo "FAIL $t (run: python3 $t)"
	tail -n 25 "$log" | sed 's/^/    /'
	failed=$((failed + 1))
done

summary="Tests: $passed passed"
[ $preexisting -eq 0 ] || summary+=", $preexisting already failing on the merge base"
[ $skipped -eq 0 ] || summary+=", $skipped not run (time budget)"
[ $failed -eq 0 ] || summary+=", $failed FAILED"
[ $unparsed -eq 0 ] || summary+=", $unparsed file(s) DO NOT PARSE"
echo "$summary"
[ $failed -eq 0 ] && [ $unparsed -eq 0 ]
