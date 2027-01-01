# The board watch's "prs" check: one line per pull request that is ready for the
# owner, which pages the phone once (the watch only sends new lines).
#
# git_publish writes prs/<repo>__<n>.json when it opens a pull request.
# hermes-pr-watch notes `ready` in it once Copilot is done, every comment is
# dealt with and nothing is running, takes that back when more work starts, and
# moves the file to prs/closed/ after a merge or close. Until 2026-12-31 the
# page came when the pull request was opened, hours too early. Now a new one
# only gets a line in the quiet status message, and one with a card for the
# owner (`gate`) is left to that card to announce.
#
# Same user and XDG_STATE_HOME as the watch. Tests: hermes-board-watch.test.py
dir=${XDG_STATE_HOME:-$HOME/.local/state}/hermes-git-publish/prs
shopt -s nullglob
for f in "$dir"/*.json; do
	jq -r '
		if .gate then empty
		elif .ready then "pull request open, waiting for your review: \(.url) (card \(.card // "-"))"
		elif (.rounds // 0) == 0 then "pull request opened, nothing to do yet: \(.url) (card \(.card // "-"))"
		else empty end' "$f"
done
