#!/usr/bin/env bash
# Text/dry-run check: the pebble-scout category instructions.
#
# Usage: pebble-scout-categories.sh <repo-root>
#
# The three files that carry the PebbleOS category instructions must state
# the three categories (watchfaces, apps / watchapps-and-companions,
# plugins) and the app-list clarification (the phone app list is a
# UI/container list, not a content kind or a fourth category). A line that
# describes the app list as a watchface, a plugin, or a fourth kind without
# negating it fails the check. Pure text: no agent is simulated.
set -euo pipefail

root="${1:?usage: pebble-scout-categories.sh <repo-root>}"

files=(
	"home/tdoggett/skills/pebble-scout/SKILL.md"
	"home/tdoggett/skills/pebble-scout/RUNBOOK.md"
	"home/tdoggett/common/optional/hermes/profiles/lab.SOUL.md"
)

status=0

for f in "${files[@]}"; do
	path="$root/$f"
	if [[ ! -f $path ]]; then
		echo "FAIL: $f: missing"
		status=1
		continue
	fi

	# The three PebbleOS category names must appear.
	for needle in "watchfaces" "watchapps-and-companions" "plugins"; do
		if ! grep -qi "$needle" "$path"; then
			echo "FAIL: $f: missing category name: $needle"
			status=1
		fi
	done

	# The app-list clarification must appear.
	for needle in "UI/container list" "fourth category"; do
		if ! grep -q "$needle" "$path"; then
			echo "FAIL: $f: missing app-list clarification: $needle"
			status=1
		fi
	done

	# The app list must not be described as a watchface, a plugin, or a fourth
	# kind: a line pairing the app list with one of those words fails unless
	# the line negates it ("not a ...").
	bad=$(grep -Ein "(app list|list of apps)[^.]*(watchface|plugin|category|kind)" "$path" |
		grep -Eiv "(is|are) not|not (a |an |the )?(watchface|plugin|content kind|fourth)" || true)
	if [[ -n $bad ]]; then
		echo "FAIL: $f: app list described as a category/kind:"
		echo "$bad"
		status=1
	fi
done

if [[ $status -eq 0 ]]; then
	echo "OK: pebble-scout category instructions present in ${#files[@]} files"
fi
exit "$status"
