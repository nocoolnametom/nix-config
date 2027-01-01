# shellcheck shell=bash
# hermes-pebble-inbox: is there a Pebble scouting video to announce?
#
# The check script of the Hermes Routine in hermes-pebble-inbox.nix. What it
# prints goes into the Routine's prompt. When there is nothing to announce its
# last line is {"wakeAgent": false}: no model runs and the Inbox stays empty.
#
# Announces, once each:
#   - a finished video: card 4 of 4 is completed. Archived cards count too,
#     because finished cards are archived. covered.jsonl is no sign of this:
#     it changes before the report and the delivery.
#   - a blocked card of a video (again, if it is unblocked and blocks again).
# The first run only notes the videos that are finished already.
#
# If the Routine's run failed or was cut off, the next check repeats
# the same announcement, up to three times. An unreadable board is reported
# once, after an hour of it (four checks); nothing is forgotten meanwhile.
#
# Environment: HERMES_HOME, STATE_DIR (this script's own), JOB_NAME (the
# Routine's name), OUTBOX (where videos are delivered, for the text), COVERED (the
# kit's covered.jsonl, for the titles), BUSY_UNIT (the model trials' unit).
# Needs hermes, jq and systemctl on PATH.
set -euo pipefail

: "${HERMES_HOME:?}" "${STATE_DIR:?}" "${JOB_NAME:?}" "${OUTBOX:?}" "${COVERED:?}" "${BUSY_UNIT:?}"

seen=$STATE_DIR/seen         # one key a line: done:<card> or blocked:<card>
pending=$STATE_DIR/pending   # the last announcement, until its run succeeded
repeats=$STATE_DIR/repeats   # how often that one was repeated
failures=$STATE_DIR/failures # unreadable boards in a row
held=$STATE_DIR/held         # a failed announcement is waiting for a model trial to end
mkdir -p "$STATE_DIR"

quiet() {
	echo '{"wakeAgent": false}'
	exit 0
}

unreadable() {
	echo "hermes-pebble-inbox: $1" >&2
	count=$(($(cat "$failures" 2>/dev/null || echo 0) + 1))
	echo "$count" >"$failures"
	[ "$count" -eq 4 ] || quiet
	echo "PROBLEM: the Hermes board could not be read for about an hour, so finished videos may go unannounced ($1)."
	exit 0
}

# While a model trial runs, this host may have no model for the Routine. Then
# say nothing and note nothing: the first check after it finds the news.
busy=""
case $(systemctl is-active "$BUSY_UNIT" 2>/dev/null || true) in
activating | active | deactivating) busy=yes ;; # deactivating: models are still coming back
esac

# Did a run finish well since the last announcement went out? One that was cut
# off (Hermes restarted) leaves the run before it in jobs.json.
if [ -s "$pending" ]; then
	job=$(jq -c --arg name "$JOB_NAME" '[.jobs[] | select(.name == $name)] | first // empty' \
		"$HERMES_HOME/cron/jobs.json" 2>/dev/null || true)
	status=ok # no such Routine: nobody to repeat it for
	if [ -e "$held" ]; then
		status=held
	elif [ -n "$job" ]; then
		status=$(jq -r '.last_status // "none"' <<<"$job")
		ran=$(date -d "$(jq -r '.last_run_at // "1970-01-01"' <<<"$job")" +%s)
		[ "$ran" -ge "$(stat -c %Y "$pending")" ] || status=unfinished
	fi
	if [ "$status" != ok ] && [ -n "$busy" ]; then
		# This quiet check will look like a good run to the next one.
		touch "$held"
		quiet
	fi
	count=$(cat "$repeats" 2>/dev/null || echo 0)
	if [ "$status" != ok ] && [ "$count" -lt 3 ]; then
		echo $((count + 1)) >"$repeats"
		rm -f "$held"
		touch "$pending"
		cat "$pending"
		exit 0
	fi
	rm -f "$pending" "$repeats" "$held"
fi
[ -z "$busy" ] || quiet

board=$(hermes kanban list --archived --json) || unreadable "hermes kanban list failed"
# {key, id, title, n} of each card worth announcing, oldest first
events=$(jq -c '
	if type != "array" then error("not a list") else . end
	| [.[]
		| . as $card
		| (.title // "" | capture("^(Pilot hermes-|Scouting video )(?<n>[0-9]+), card (?<i>[0-9]+) of (?<of>[0-9]+):")
			// {n: "", i: "", of: "x"}) as $part
		| select($part.n != "" or (.title // "" | startswith("Start pebble-scout weekly run")))
		| if .status == "blocked" then {kind: "blocked"}
			elif $part.i == $part.of and .completed_at != null and (.status == "done" or .status == "archived")
			then {kind: "done"}
			else empty end
		| {key: "\(.kind):\($card.id)", kind, id: $card.id, title: $card.title, n: $part.n, at: ($card.completed_at // 0)}]
	| sort_by(.at)[]' <<<"$board") || unreadable "the board was not the expected JSON"

keys=$(jq -r .key <<<"$events")
if [ ! -e "$seen" ]; then
	grep '^done:' <<<"$keys" >"$seen" || true
fi

text=""
while IFS= read -r event; do
	[ -n "$event" ] || continue
	key=$(jq -r .key <<<"$event")
	! grep -qxF -- "$key" "$seen" || continue
	id=$(jq -r .id <<<"$event")
	title=$(jq -r .title <<<"$event")
	n=$(jq -r .n <<<"$event")
	card=$(hermes kanban show "$id" --json) || unreadable "hermes kanban show $id failed"
	if [ "$(jq -r .kind <<<"$event")" = "done" ]; then
		text+="FINISHED VIDEO: hermes-$n"$'\n'"Files, on bill: $OUTBOX/hermes-$n/"$'\n'
		# From the kit's record, not the summary: that may only have initials,
		# and the model then makes up names for them.
		titles=$(jq -Rrn --arg where "hermes-$n" \
			'[inputs | fromjson? | select(.where == $where) | .title] | join("; ")' "$COVERED" 2>/dev/null || true)
		text+="Titles: ${titles:-not recorded yet}"$'\n'
		detail=$(jq -r '.latest_summary // "(the card has no summary)"' <<<"$card")
	else
		text+="BLOCKED CARD${n:+ of hermes-$n}"$'\n'
		detail=$(jq -r '
			([.events[]? | select(.kind == "blocked") | .payload.reason? // empty] | last)
			// .task.last_failure_error // .latest_summary // "(no reason given)"' <<<"$card")
	fi || unreadable "card $id was not the expected JSON"
	text+="Card: $id, $title"$'\n'"What the card says:"$'\n'"$detail"$'\n\n'
done <<<"$events"
rm -f "$failures"

# Finished cards stay known even if they are deleted; blocked ones only while
# they are blocked.
{
	grep '^done:' "$seen" || true
	printf '%s\n' "$keys"
} | sed '/^$/d' | sort -u >"$seen.new"
if [ -n "$text" ]; then
	printf '%s' "$text" >"$pending"
	rm -f "$repeats"
fi
mv "$seen.new" "$seen"

[ -n "$text" ] || quiet
printf '%s' "$text"
