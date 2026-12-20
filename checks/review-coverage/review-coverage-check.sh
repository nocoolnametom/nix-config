#!/usr/bin/env bash
# review-coverage-check.sh — offline check that a review card's "Check:"
# bullets are all covered by an explicit review comment.
#
# Usage:
#   review-coverage-check.sh --card <card-file> --coverage <coverage-file>
#
# Card file: the review card body. Every bullet line that looks like
#   - Check: <text>
# counts as a listed check (optional markdown bold around "Check:").
#
# Coverage file: the reviewer's review comment. Each covered check appears
# as a coverage line:
#   - Check: <text> — evidence: <what was done and observed>
#   - Check: <text> — not checked — <reason>
# A line with "not checked" but no reason, or with no "evidence:", does NOT
# cover a bullet (it is ambiguous). Coverage text must be the same check
# (normalized: lowercase, alphanumeric only, words collapsed).
#
# Exit 0: every listed check is covered (evidence, or explicit not-checked
#         reason, reported as caveat).
# Exit 1: any check is missing or ambiguous; one MISSING line per gap.
#
# Output: one line per check — "ok <n>: <text>", "caveat <n>: <text>",
# "MISSING <n>: <text>".
set -u

card=""
coverage=""
while [ "$#" -gt 0 ]; do
	case "$1" in
	--card)
		card="$2"
		shift 2
		;;
	--coverage)
		coverage="$2"
		shift 2
		;;
	*)
		echo "unknown argument: $1" >&2
		exit 2
		;;
	esac
done
if [ -z "$card" ] || [ -z "$coverage" ]; then
	echo "usage: $0 --card <file> --coverage <file>" >&2
	exit 2
fi

# A missing or unreadable input would make grep fail, and list_checks
# discards that failure: the checker would report "nothing to verify" and
# exit 0, passing a review whose checks were never read.
for input in "$card" "$coverage"; do
	if [ ! -f "$input" ] || [ ! -r "$input" ]; then
		echo "error: input file not found or unreadable: $input" >&2
		exit 2
	fi
done

normalize() {
	printf '%s' "$1" | tr '[:upper:]' '[:lower:]' | tr -c '[:alnum:]' ' ' | tr -s ' ' | xargs
}

list_checks() {
	# Extract the text of every "Check:" bullet, one per line, skipping blanks.
	# The grep above accepts "check:" case-insensitively, so the prefix
	# strip must be too (sed /I): otherwise a lowercase bullet keeps its
	# "check" word in the key and never matches canonical coverage.
	grep -iE '^[[:space:]]*[-*][[:space:]]*(\*\*)?Check:(\*\*)?[[:space:]]*.+$' "$1" |
		sed -E 's/^[[:space:]]*[-*][[:space:]]*(\*\*)?Check:(\*\*)?[[:space:]]*//I; s/[[:space:]]*$//' |
		tr -d '\r' ||
		true
}

checks=$(list_checks "$card")

if [ -z "$checks" ]; then
	echo "no Check: bullets found in card; nothing to verify"
	exit 0
fi

n=0
missing=0
while IFS= read -r check_text; do
	[ -z "$check_text" ] && continue
	n=$((n + 1))
	key=$(normalize "$check_text")
	verdict="missing"
	caveat_reason=""
	while IFS= read -r line; do
		raw=$(printf '%s' "$line" | sed -E 's/^[[:space:]]*[-*][[:space:]]*(\*\*)?Check:(\*\*)?[[:space:]]*//I')
		before=$(printf '%s' "$raw" | sed -E 's/[[:space:]]*(—|–|-|:)[[:space:]]*evidence:.*$//I')
		before=$(printf '%s' "$before" | sed -E 's/[[:space:]]*(—|–|-|:)[[:space:]]*not checked.*$//I')
		[ "$(normalize "$before")" = "$key" ] || continue
		lc=$(printf '%s' "$line" | tr '[:upper:]' '[:lower:]')
		if printf '%s' "$lc" | grep -qE 'not checked'; then
			# Emit a reason only when one actually follows the separator: a
			# failed substitution leaves the input unchanged, and a bare
			# "... — not checked" line would then pass as its own reason.
			# sed -n ... p prints only on a match, so no match means empty.
			reason=$(printf '%s' "$line" | sed -nE 's/^.*not checked[[:space:]]*(—|–|-|:)[[:space:]]*(.+)$/\2/pI')
			reason=$(printf '%s' "$reason" | tr -d '\r' | sed -E 's/^[[:space:]]*//; s/[[:space:]]*$//')
			if [ -n "$reason" ]; then
				verdict="caveat"
				caveat_reason="$reason"
				break
			else
				verdict="ambiguous"
				continue
			fi
		elif printf '%s' "$lc" | grep -qE 'evidence:'; then
			evidence=$(printf '%s' "$line" | sed -E 's/.*evidence:[[:space:]]*//I')
			evidence=$(printf '%s' "$evidence" | tr -d '\r' | sed -E 's/^[[:space:]]*//; s/[[:space:]]*$//')
			if [ -n "$evidence" ]; then
				verdict="evidence"
				break
			else
				verdict="ambiguous"
				continue
			fi
		else
			verdict="ambiguous"
			continue
		fi
	done < <(list_checks "$coverage")

	case "$verdict" in
	evidence)
		printf 'ok %d: %s\n' "$n" "$check_text"
		;;
	caveat)
		printf 'caveat %d: %s — %s\n' "$n" "$check_text" "$caveat_reason"
		;;
	*)
		printf 'MISSING %d: %s\n' "$n" "$check_text"
		missing=$((missing + 1))
		;;
	esac
done <<<"$checks"

if [ "$missing" -gt 0 ]; then
	echo "review coverage FAILED: $missing of $n checks missing" >&2
	exit 1
fi
echo "review coverage OK: $n checks covered"
exit 0
