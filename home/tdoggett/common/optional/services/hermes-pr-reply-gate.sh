# shellcheck shell=bash
# reply_gate: may a card post a reply on its pull request now?
#
# git_pr_reply (hermes-git-publish.nix, comment mode) calls this before
# posting. A reply says what changed, so the work it describes must already
# be on the pull request: on 2026-12-19 PR #38's follow-up posted five
# "fixed" replies while its edits sat uncommitted in the wrong clone and the
# branch had not moved. Replies that change no code ("out of scope") pass as
# long as nothing is left uncommitted or unpublished.
#
#   reply_gate DIRTY TIP HEAD AHEAD PR_HEAD
#     DIRTY    `git status --porcelain --untracked-files=no` of the clone
#     TIP      the branch's commit in the clone
#     HEAD     the clone's HEAD commit
#     AHEAD    "yes" if HEAD is a detached descendant of TIP (commits left
#              off the branch), anything else otherwise
#     PR_HEAD  the pull request's head commit on GitHub
#
# Prints the refusal and returns 1, or returns 0.
reply_gate() {
	local dirty=$1 tip=$2 head=$3 ahead=$4 pr_head=$5
	if [ -n "$dirty" ]; then
		printf '%s\n' "Not posted: the clone has uncommitted changes, so a reply would describe work the pull request doesn't have:" \
			"$dirty" \
			"Commit them on the branch and publish with git_publish first (or, if they don't belong to this pull request, remove them), then reply."
		return 1
	fi
	if [ "$ahead" = yes ]; then
		printf '%s\n' "Not posted: your commits are on a detached HEAD (${head:0:8}), not on the branch (${tip:0:8}), so the pull request doesn't have them. Move the branch (git update-ref refs/heads/<branch> HEAD ${tip}), publish with git_publish, then reply."
		return 1
	fi
	if [ "$tip" != "$pr_head" ]; then
		printf '%s\n' "Not posted: the branch is at ${tip:0:8} but the pull request is at ${pr_head:0:8}: what you'd reply about isn't published. Publish with git_publish first, then reply citing the commit."
		return 1
	fi
	return 0
}

# reply_file_gate: does an inline reply describe a change the pull request has?
#
# On 2026-12-19 PR #39's follow-up answered four comments on
# hermes-board-follow-up.sh with "fixed (commit 7772b5c)"; that commit touched
# only hermes-board-watch.nix. A reply to an inline comment passes when a
# commit since the comment changed the commented file, or a file the comment
# names (Copilot often asks for the change elsewhere: "add it to the system
# unit in hosts/.../hermes-system.nix"). A reply that changes nothing says so
# up front with "No change:".
#
#   reply_file_gate REPLY PATH COMMENT CHANGED
#     REPLY    the reply's text
#     PATH     the file the inline comment is on ("" for none)
#     COMMENT  the inline comment's text
#     CHANGED  files changed between the comment's commit and the branch tip,
#              one per line, or "unknown" if that couldn't be worked out
#
# Prints the refusal and returns 1, or returns 0.
reply_file_gate() {
	local reply=$1 path=$2 comment=$3 changed=$4 file
	[ -n "$path" ] || return 0
	[ "$changed" != unknown ] || return 0
	shopt -s nocasematch
	if [[ $reply =~ ^[[:space:]]*no\ change ]]; then
		shopt -u nocasematch
		return 0
	fi
	shopt -u nocasematch
	while IFS= read -r file; do
		[ -n "$file" ] || continue
		[ "$file" = "$path" ] && return 0
		[[ $comment == *"$file"* || $comment == *"${file##*/}"* ]] && return 0
	done <<<"$changed"
	printf '%s\n' "Not posted: no commit since this comment changes $path (or a file the comment names), so a reply saying it is fixed would be false." \
		"If you fixed it, the fix isn't on the branch: make it in $path, commit, publish with git_publish, then reply naming the commit." \
		'If you are deliberately changing nothing for this comment, start the reply with "No change:" and say why.'
	return 1
}
