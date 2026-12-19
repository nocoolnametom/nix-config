# Resume blocked Kanban cards that a person has answered.
#
# Usage: hermes-board-resume AUTHOR...
#
# A blocked card waits for a person. When the newest comment since the card
# last blocked is by one of AUTHOR, that person has answered, so the card is
# unblocked and the next dispatch starts it with the comment in view. A later
# comment by Hermes itself (the main profile noting that a follow-up chain
# replaced the card, say) keeps it blocked, and so does a block that comes
# after the comment. Needs `hermes` (run as the service user) and `jq`.
set -euo pipefail

(($# > 0)) || exit 0
people=$(printf '%s\n' "$@" | jq -R . | jq -sc .)

for id in $(hermes kanban list --json | jq -r '.[] | select(.status == "blocked") | .id'); do
	card=$(hermes kanban show "$id" --json) || continue
	author=$(jq -r '
		(.events | sort_by(.created_at)) as $events
		| (([$events[] | select(.kind == "blocked")] | last | .created_at) // 0) as $blocked
		| ([$events[] | select(.kind == "commented" and .created_at > $blocked)] | last | .payload.author) // ""
	' <<<"$card")
	if [[ -n $author ]] && jq -e --arg a "$author" 'index($a) != null' <<<"$people" >/dev/null; then
		if hermes kanban unblock "$id"; then
			echo "unblocked $id: answered by $author"
		else
			echo "could not unblock $id (answered by $author)" >&2
		fi
	fi
done
