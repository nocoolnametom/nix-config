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
