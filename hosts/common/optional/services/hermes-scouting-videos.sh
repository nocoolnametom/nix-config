# shellcheck shell=bash
# hermes-scouting-videos: put the next Pebble scouting video on the Hermes
# board, as four chained cards (record, write, build, check).
#
# The cards' text is in the pebble-vids repo (CARDS_DIR/1.md to 4.md), not
# here: the first line is the card's name ("# choose and record"), the rest
# its instructions, with @N@ for the video's number. The videos may only say
# "made with local AI" if a local model wrote those files.
#
# Creates nothing, and says why, while:
#   - a card file is missing;
#   - a card of the last video is unfinished;
#   - the last video has no "- hermes-<n>: ..." line in REVIEWS_FILE, the
#     owner's word on it (each video should learn from the one before).
# A set that was only partly created (Hermes went away half way) is completed.
#
# Environment: CARDS_DIR, REVIEWS_FILE, WRITER_MODEL, CHECKER_MODEL (the last
# card's, a different model on purpose), PROVIDER, ASSIGNEE, MAX_RUNTIME.
# Needs hermes and jq on PATH.
set -euo pipefail

: "${CARDS_DIR:?}" "${REVIEWS_FILE:?}" "${WRITER_MODEL:?}" "${CHECKER_MODEL:?}"
: "${PROVIDER:?}" "${ASSIGNEE:?}" "${MAX_RUNTIME:?}"

skip() {
	echo "hermes-scouting-videos: $*; no cards created"
	exit 0
}

for i in 1 2 3 4; do
	[ -s "$CARDS_DIR/$i.md" ] || skip "$CARDS_DIR/$i.md is missing"
done

# number, card, status and id of every scouting card, archived ones included
cards=$(hermes kanban list --archived --json | jq '
	[.[] | . as $card | (.title | capture("^Scouting video (?<n>[0-9]+), card (?<i>[1-4]) of 4: "))
	| {n: (.n | tonumber), i: (.i | tonumber), id: $card.id, status: $card.status}]')
n=$(jq 'map(.n) | max // 0' <<<"$cards")
have=$(jq --argjson n "$n" '[.[] | select(.n == $n) | .i] | unique | length' <<<"$cards")

if [ "$n" -eq 0 ] || [ "$have" -eq 4 ]; then
	open=$(jq -r --argjson n "$n" '[.[] | select(.n == $n and .status != "done" and .status != "archived")
		| "\(.id) (\(.status))"] | join(", ")' <<<"$cards")
	[ -z "$open" ] || skip "video $n is unfinished: $open"
	# Up to three leading spaces, as Markdown allows; four is an example block.
	if [ "$n" -gt 0 ] && ! grep -qsE "^ {0,3}- hermes-$n: *[^ ]" "$REVIEWS_FILE"; then
		skip "video $n has no review in $REVIEWS_FILE"
	fi
	n=$((n + 1))
fi

parent=""
for i in 1 2 3 4; do
	id=$(jq -r --argjson n "$n" --argjson i "$i" \
		'[.[] | select(.n == $n and .i == $i) | .id] | first // empty' <<<"$cards")
	if [ -z "$id" ]; then
		name=$(head -n 1 "$CARDS_DIR/$i.md")
		name=${name//@N@/$n}
		body=$(tail -n +2 "$CARDS_DIR/$i.md")
		model=$WRITER_MODEL
		[ "$i" -lt 4 ] || model=$CHECKER_MODEL
		args=(--assignee "$ASSIGNEE" --provider "$PROVIDER" --model "$model"
			--max-runtime "$MAX_RUNTIME" --max-retries 3 --created-by scouting-videos
			--idempotency-key "hermes-$n-$i" --body-file - --json)
		[ -z "$parent" ] || args+=(--parent "$parent")
		id=$(hermes kanban create "${args[@]}" "Scouting video $n, card $i of 4: ${name#\# }" \
			<<<"${body//@N@/$n}" | jq -er .id)
		echo "hermes-scouting-videos: created $id (video $n, card $i)"
	fi
	parent=$id
done
