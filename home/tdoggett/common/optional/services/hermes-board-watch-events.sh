# The board watch's "events" check: which cards wait for a person.
#
# One line per finding, which the watch dedupes and hermes-board-notify.sh
# words for the phone:
#   review <id> <assignee|-> <title>    a card in review
#   ask {"id","title","text"}           a blocked card with a question for Tom
#   stuck {"id","title"}                blocked for 2 hours without one
#
# Most blocked cards are not a question for Tom: they carry a review's
# findings or a failed step, which the main profile (woken for each) handles.
# So a card only asks when its block reason, or an agent's comment since, has
# a line starting "ASK TOM:" (the format is in the main and worker SOULs). One
# that stays blocked without that may be forgotten, which `stuck` reports.
#
# Needs `hermes` and `jq`. A board that can't be read must not look like an
# empty one: exit 2, which the watch reports as "check failed".
set -euo pipefail

now=${HERMES_BOARD_WATCH_NOW:-$(date +%s)}
board=$(hermes kanban list --json) || {
	echo "hermes kanban list failed" >&2
	exit 2
}
jq -r '.[] | select(.status == "review") | "review \(.id) \(.assignee // "-") \(.title)"' <<<"$board"
for id in $(jq -r '.[] | select(.status == "blocked") | .id' <<<"$board"); do
	card=$(hermes kanban show "$id" --json) || {
		echo "hermes kanban show $id failed" >&2
		exit 2
	}
	jq -r --arg id "$id" --argjson now "$now" '
		.task.title as $title
		| ([.events[]? | select(.kind == "blocked")] | last) as $block
		| ($block.created_at // $now) as $since
		| ([{at: $since, body: ($block.payload.reason // "")}]
			+ [.comments[]? | select(.created_at >= $since and (.author | IN("tom", "claude") | not)) | {at: .created_at, body: (.body // "")}]
			| sort_by(.at)
			| map(.body as $b | $b | match("(^|\\n)[ \\t*#>]*ASK TOM:[ \\t*]*") | $b[(.offset + .length):])
			| last) as $ask
		| if ($ask // "" | test("\\S")) then "ask \({$id, $title, text: $ask} | tojson)"
			elif $now - $since >= 7200 then "stuck \({$id, $title} | tojson)"
			else empty end
	' <<<"$card"
done
