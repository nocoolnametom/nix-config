# shellcheck shell=bash
# dropped_files_gate: does an update to a pull request still change every file
# it changed before?
#
# git_publish (hermes-git-publish.nix) calls this before pushing to a branch
# whose pull request is open. A merge of main that resolves a conflict by
# taking main's side drops the pull request's change to that file, and the
# card then reports the conflict as resolved: on 2026-12-19 PR #31's merge
# card took main's hermes-system.nix whole, leaving its new script unwired,
# and PR #35's took main's flake.lock, losing the Clef unpin the PR exists
# for. A file may still be dropped on purpose (a reviewer asked for it); the
# commit that does it then says so on a line of its own, `Drops: <file> <why>`.
# Naming the file in passing isn't enough: #31's merge commit was titled
# "Resolve hermes-system.nix conflict by taking upstream version".
#
#   dropped_files_gate BEFORE AFTER MESSAGES
#     BEFORE    files the pull request changed at its current head (from its
#               merge base with main), one per line
#     AFTER     the same for the commit about to be pushed
#     MESSAGES  the messages of the commits being added
#
# Prints the refusal and returns 1, or returns 0.
dropped_files_gate() {
	local before=$1 after=$2 messages=$3 file dropped=()
	while IFS= read -r file; do
		[ -n "$file" ] || continue
		grep -qxF -- "$file" <<<"$after" && continue
		grep -qiE -- "^[[:space:]]*drops:.*(^|[[:space:]/])${file##*/}([[:space:]]|$)" <<<"$messages" && continue
		dropped+=("$file")
	done <<<"$before"
	[ ${#dropped[@]} -eq 0 ] && return 0
	printf '%s\n' "Not pushed: the pull request changes these files, and after your commits it no longer does:" \
		"${dropped[@]/#/  }" \
		"Usually a merge took main's side of a conflict and dropped the pull request's own change. Redo the resolution so the file keeps both: main's new lines and the pull request's change (\`git diff <merge-base> <old head> -- <file>\` shows what the pull request changed). If dropping it is right (a reviewer asked for it), add a line \`Drops: <file> <why>\` to the commit message that does it (git commit --amend before publishing), then publish again."
	return 1
}
