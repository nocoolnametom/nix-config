# shellcheck shell=bash
# Content gates git_publish (hermes-git-publish.nix) runs before pushing a
# branch for a pull request. Each catches a way a card's branch looked
# finished on 2026-12-19 without being so. Each prints its refusal and
# returns 1, or returns 0. (Commits titled "wip:" are not refused: the worker
# SOUL asks for them at every milestone, so a crash loses nothing.)

# unimported_nix_gate GITDIR REV ADDED MESSAGES
#   GITDIR    a git directory holding REV
#   REV       the commit about to be pushed
#   ADDED     .nix files the branch adds (from its merge base), one per line
#   MESSAGES  the messages of the branch's commits
#
# A new .nix file must be used: some other .nix file at REV names it (its
# file name, or its directory's for a default.nix). PR #35's follow-up
# answered a review by adding hosts/common/optional/services/timeout-settings.nix,
# which nothing imported and which set options that don't exist; the reply
# said the timeouts were fixed. A file that is meant to stand alone says so
# on a commit message line `Unimported: <file> <why>`. Files at the top of
# the repository (flake.nix, shell.nix) are entry points and pass.
unimported_nix_gate() {
	local gitdir=$1 rev=$2 added=$3 messages=$4 file needle unused=()
	while IFS= read -r file; do
		[ -n "$file" ] || continue
		case $file in
		*/*.nix) ;;
		*) continue ;;
		esac
		needle=${file##*/}
		if [ "$needle" = default.nix ]; then
			needle=${file%/default.nix}
			needle=${needle##*/}
		fi
		git -C "$gitdir" grep -lF -e "$needle" "$rev" -- '*.nix' 2>/dev/null |
			grep -vxF -e "$rev:$file" | grep -q . && continue
		grep -qiE -- "^[[:space:]]*unimported:.*(^|[[:space:]/])${file##*/}([[:space:]]|$)" <<<"$messages" && continue
		unused+=("$file")
	done <<<"$added"
	[ ${#unused[@]} -eq 0 ] && return 0
	printf '%s\n' "Not pushed: these new .nix files are not used by anything (no other .nix file names them):" \
		"${unused[@]/#/  }" \
		'A new module does nothing until something imports it, so a fix that lives only there changes nothing. Make the change where the setting already lives (`git grep -n <option name>`), or import the new file where it belongs and check with `nix eval` that the option has the value you meant. If the file really stands alone, add a line `Unimported: <file> <why>` to a commit message, then publish again.'
	return 1
}

# test_rigging_gate DIFF MESSAGES
#   DIFF      `git diff -U0` of the branch (from its merge base), test files
#             left out
#   MESSAGES  the messages of the branch's commits
#
# Product code must not change its behaviour to satisfy a test. PR #36's
# follow-up made a batch mark every file done without rendering and post
# "dummy" jobs, commented "Simulate posting to increment test post_count".
# The words matched here are rare in real code; a line that needs them anyway
# is allowed by a commit message line `Test-hook: <file> <why>`.
test_rigging_gate() {
	local diff=$1 messages=$2 hits file kept=()
	hits=$(awk '
		/^\+\+\+ / { f = substr($0, 7); next }
		/^\+/ { print f ": " substr($0, 2) }
	' <<<"$diff" | grep -iE "test[- ]?(env|environment)s?\b|testing environment|\b(satisf(y|ies)|increment|fake|simulat(e|es|ed|ing)) (the |a )?(tests?|test's)\b|PYTEST_CURRENT_TEST|unittest.{0,5} in sys\.modules|[\"']dummy[\"']|for (the )?tests? (to )?pass")
	[ -z "$hits" ] && return 0
	while IFS= read -r line; do
		file=${line%%: *}
		grep -qiE -- "^[[:space:]]*test-hook:.*(^|[[:space:]/])${file##*/}([[:space:]]|$)" <<<"$messages" && continue
		kept+=("$line")
	done <<<"$hits"
	[ ${#kept[@]} -eq 0 ] && return 0
	printf '%s\n' "Not pushed: these added lines look like product code bent to satisfy a test:" \
		"${kept[@]/#/  }" \
		"If a test fails, fix the code's real behaviour or fix the test; never make the product fake a result for it. If the line is genuine (e.g. a documented test hook), add a line \`Test-hook: <file> <why>\` to a commit message, then publish again."
	return 1
}

# format_commits_gate GITDIR FROM TO
#   GITDIR  a git directory holding the commits
#   FROM    the last commit already on the pull request (or the base)
#   TO      the commit about to be pushed
#
# A commit whose subject says it only formats (format, whitespace, shfmt,
# nixfmt, trim, lint, style) must change whitespace only: every file it
# touches is the same once all whitespace is removed, so a formatter's
# re-wrapping passes. PR #31's "wip: format hermes-board-advance.sh after
# shfmt}" deleted 136 lines of logic, and PR #40's "wip: trim trailing
# whitespace" gutted the viewer (2026-12-19).
format_commits_gate() {
	local gitdir=$1 from=$2 to=$3 commit subject file bad=()
	while IFS= read -r commit; do
		[ -n "$commit" ] || continue
		subject=$(git -C "$gitdir" log -1 --format=%s "$commit")
		grep -qiE '\b(format(ting|ted)?|whitespace|shfmt|nixfmt|black|trim|lint|style)\b' <<<"$subject" || continue
		while IFS= read -r file; do
			[ -n "$file" ] || continue
			[ "$(git -C "$gitdir" show "$commit^:$file" 2>/dev/null | tr -d '[:space:]')" = \
				"$(git -C "$gitdir" show "$commit:$file" 2>/dev/null | tr -d '[:space:]')" ] && continue
			bad+=("${commit:0:8} \"$subject\": $file")
		done < <(git -C "$gitdir" diff-tree --no-commit-id --name-only -r "$commit")
	done < <(git -C "$gitdir" rev-list --no-merges "$from..$to")
	[ ${#bad[@]} -eq 0 ] && return 0
	printf '%s\n' "Not pushed: these commits say they only format, but they change more than whitespace:" \
		"${bad[@]/#/  }" \
		'Check what the commit really does (`git show -w <sha>`). If it removed or changed code by accident, restore it (`git checkout <sha>^ -- <file>`, then run the formatter again). If the change is meant, commit it under a message that says what it changes; formatting goes in a commit of its own.'
	return 1
}

# removed_tests_gate DIFF MESSAGES
#   DIFF      `git diff -U0` of the branch's test files (from its merge base)
#   MESSAGES  the messages of the branch's commits
#
# A branch must not drop existing tests. t_66a8679a (2026-12-20) replaced a
# whole test file with one new test, losing seven, including the ones another
# pull request had just added. A Python test function (`def test_...`) or
# test class (`class Test...` / `class ...Test(`) removed by the branch and
# not added back under the same name anywhere in the diff is refused. A
# removal that is meant says so on a commit message line
# `Tests-removed: <name> <why>`.
removed_tests_gate() {
	local diff=$1 messages=$2 removed added name gone=()
	removed=$(grep -E '^-[[:space:]]*(async[[:space:]]+)?def[[:space:]]+test_|^-[[:space:]]*class[[:space:]]+[A-Za-z0-9_]*Test' <<<"$diff" |
		sed -E 's/^-[[:space:]]*(async[[:space:]]+)?(def|class)[[:space:]]+([A-Za-z0-9_]+).*/\3/' | sort -u)
	[ -z "$removed" ] && return 0
	added=$(grep -E '^\+[[:space:]]*(async[[:space:]]+)?(def|class)[[:space:]]+' <<<"$diff" |
		sed -E 's/^\+[[:space:]]*(async[[:space:]]+)?(def|class)[[:space:]]+([A-Za-z0-9_]+).*/\3/' | sort -u)
	while IFS= read -r name; do
		grep -qxF -- "$name" <<<"$added" && continue
		grep -qiE -- "^[[:space:]]*tests-removed:.*(^|[[:space:],])${name}([[:space:],]|$)" <<<"$messages" && continue
		gone+=("$name")
	done <<<"$removed"
	[ ${#gone[@]} -eq 0 ] && return 0
	printf '%s\n' "Not pushed: the branch deletes these existing tests:" \
		"${gone[@]/#/  }" \
		'Existing tests guard behaviour someone already relied on, so add new tests beside them instead of replacing the file (`git diff <base> -- <test file>` shows what went). Restore them with `git checkout <base> -- <test file>` and add yours again. If a test really must go (the behaviour it checks was removed on purpose), add a line `Tests-removed: <name> <why>` to a commit message, then publish again.'
	return 1
}
