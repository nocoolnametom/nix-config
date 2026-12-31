# Release ready Kanban cards that Hermes holds back over a pull request link.
#
# Usage: hermes-board-release
#
# Hermes doesn't start a ready card when a comment from the last 24 hours links
# to a GitHub pull request (`respawn_guarded`, reason `active_pr`): the card's
# earlier worker may have opened it, and another would open a second one. It
# never looks further, so a card that merely waited for a pull request, and was
# unblocked once that was merged, stays held for the rest of the 24 hours.
#
# This releases a held card when the hold can't be right: it has never run, or
# it was unblocked after the newest link was posted. Any other held card waits.
# Hermes lifts the hold when a card is handed to another profile, so the card
# is unassigned and given back to its own. Needs `hermes` (run as the service
# user) and `jq`.
set -euo pipefail

for id in $(hermes kanban list --json | jq -r '.[] | select(.status == "ready") | .id'); do
	card=$(hermes kanban show "$id" --json) || continue
	profile=$(jq -r '
		def newest(f): [.events[] | select(f) | .created_at] | max // 0;
		([.comments[]
			| select((.body // "") | test("https?://github\\.com/[^/\\s]+/[^/\\s]+/pull/[0-9]+"; "i"))
			| .created_at] | max) as $link
		| if newest(.kind == "respawn_guarded" and .payload.reason == "active_pr") > newest(.kind == "assigned")
			and $link != null
			and ((.runs | length) == 0 or newest(.kind == "unblocked") >= $link)
		then .task.assignee // "" else "" end
	' <<<"$card")
	[[ -n $profile ]] || continue

	if ! hermes kanban assign "$id" none >/dev/null; then
		echo "could not release $id" >&2
		continue
	fi
	# Nothing starts an unassigned card, so don't leave it that way.
	for try in 1 2 3; do
		if hermes kanban assign "$id" "$profile" >/dev/null; then
			echo "released $id to $profile: held over a pull request it didn't open"
			continue 2
		fi
		sleep "$try"
	done
	echo "$id is left UNASSIGNED: run 'hermes kanban assign $id $profile'" >&2
	exit 1
done
