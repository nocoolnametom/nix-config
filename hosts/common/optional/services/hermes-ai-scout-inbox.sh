# shellcheck shell=bash
# hermes-ai-scout-inbox: is there a finished AI scout report to post?
#
# The check script of the Hermes Routine in hermes-ai-scout.nix. What it prints
# goes into the prompt of a model without tools, which repeats it as the Inbox
# note. When there is nothing to post the last line is {"wakeAgent": false}:
# no model runs and the Inbox stays empty. A week whose report is still missing
# after two days is said so, once.
#
# A note counts as posted when the Routine's run succeeded. If it failed or was
# cut off, the next check tries again, three times in all.
#
# Environment: DIR (the scout's folder), JOBS (Hermes's jobs.json), JOB_NAME
# (the Routine's name), BUSY_UNIT (the model trials' unit); TITLE (the note's
# heading) and IDEAS=0 (no line about ideas) for hermes-failure-reports.nix.
set -euo pipefail
shopt -s nullglob
: "${DIR:?}" "${JOBS:?}" "${JOB_NAME:?}" "${BUSY_UNIT:?}"

posted=$DIR/posted   # one date a line, or "missing <date>"
pending=$DIR/pending # the note last given to the model, until its run is known
tries=$DIR/tries     # how often that one was given
touch "$posted"

if [ -s "$pending" ]; then
	note=$(cat "$pending")
	job=$(jq -c --arg name "$JOB_NAME" '[.jobs[] | select(.name == $name)] | first // {}' "$JOBS")
	ran=$(date -d "$(jq -r '.last_run_at // "1970-01-01"' <<<"$job")" +%s)
	if [ "$(jq -r .last_status <<<"$job")" = ok ] && [ "$ran" -ge "$(stat -c %Y "$pending")" ]; then
		echo "$note" >>"$posted"
		rm -f "$tries"
	elif [ "$(wc -l <"$tries")" -ge 3 ]; then
		echo "$note" >>"$posted"
		rm -f "$tries"
		echo "gave up posting: $note" >&2
	fi
	rm -f "$pending"
fi

# During a model trial this host may have no model; the first check after it posts.
case $(systemctl is-active "$BUSY_UNIT" 2>/dev/null || true) in
activating | active | deactivating)
	echo '{"wakeAgent": false}'
	exit 0
	;;
esac

ideas() { # $1 = the report's date. Always a line, so that the list isn't forgotten.
	local line=
	if [ -s "$DIR/ideas.jsonl" ]; then
		# Lines a model wrote: one that isn't JSON is skipped.
		line=$(jq -Rrs --arg date "$1" '
			[split("\n")[] | fromjson? | objects | select(.idea | type == "string")]
			| group_by(.idea)
			| map(select((map(.status // empty) | last) | IN("declined", "done") | not))
			| map(select(map(.date // "") | min == $date) | .[0].idea | gsub("\\s+"; " ") | .[:100]) as $new
			| if length == 0 then empty
				else "\(length) collected, \($new | length) new this time" + (if $new == [] then "" else ": " + ($new | join("; ")) end)
				end' "$DIR/ideas.jsonl")
	fi
	echo
	echo "**Ideas:** ${line:-none collected yet}. In the main chat, ask Hermes \"what ideas have you collected?\", or name one to get a plan for it."
}
give() { # $1 = what to note as posted
	echo "$1" >"$pending"
	echo >>"$tries"
	exit 0 # one report a note; a later run has the next one
}
for items in "$DIR"/items-*.md; do
	date=${items##*/items-}
	date=${date%.md}
	report=$DIR/report-$date.md
	! grep -Fxq "$date" "$posted" || continue
	if [ -s "$report" ]; then
		echo "**${TITLE:-AI scout}, $date**"
		echo
		cat "$report"
		[ "${IDEAS:-1}" = 0 ] || ideas "$date"
		give "$date"
	elif [ -n "$(find "$items" -mmin +2880)" ] && ! grep -Fxq "missing $date" "$posted"; then
		echo "${TITLE:-AI scout}: the card of $date has written no report in two days. Its items are in $items."
		give "missing $date"
	fi
done
echo '{"wakeAgent": false}'
