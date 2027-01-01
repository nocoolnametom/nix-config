# shellcheck shell=bash
# hermes-ai-scout-inbox: print each finished AI scout report once.
#
# The whole of a Hermes Routine without a model (hermes-ai-scout.nix): what this
# prints is posted in the Inbox as it is, and nothing is posted when it prints
# nothing. A week whose report is still missing after two days is said so, once.
#
# Environment: DIR (the scout's folder).
set -euo pipefail
shopt -s nullglob
: "${DIR:?}"

posted=$DIR/posted # one date a line
touch "$posted"

for items in "$DIR"/items-*.md; do
	date=${items##*/items-}
	date=${date%.md}
	report=$DIR/report-$date.md
	if [ -s "$report" ]; then
		grep -Fxq "$date" "$posted" && continue
		echo "**AI scout, $date**"
		echo
		cat "$report"
		echo "$date" >>"$posted"
		exit 0 # one report a note; the next run has the next one
	elif [ -n "$(find "$items" -mmin +2880)" ] && ! grep -Fxq -e "$date" -e "missing $date" "$posted"; then
		echo "AI scout: the card of $date has written no report in two days. Its items are in $items."
		echo "missing $date" >>"$posted"
		exit 0
	fi
done
