#!/usr/bin/env bash
# hermes-board-follow-up: auto-create a follow-up chain for a blocked review.
#
# Usage: hermes-board-follow-up [--grace-minutes N] [--created-by NAME] AUTHOR...
#
# Runs inside the board-advance pass, after hermes-board-resume. A review card
# that returned a required-changes verdict and whose parent implement card is
# done gets a follow-up chain: a fresh implement -> review -> test/PR chain.
# The old review stays blocked as the record, with a comment naming the chain
# and the old test/PR card it supersedes ("do not run it").
#
# Only a "VERDICT: required-changes" line in a comment auto-follows. A
# "VERDICT: needs-tom" line, or a blocked reason naming Tom (or without any
# verdict line) never auto-follows: it stays on Tom's page.
#
# Grace period: a review younger than the grace period is left alone so Tom
# can answer first. A comment since the block by AUTHOR (the same list the
# resume step resumes for) means the resume step owns the card: it is left
# alone.
#
# Idempotence: an old review with a "Follow-up chain created" comment is
# skipped, and every created card carries an idempotency key, so a second
# pass creates nothing.

set -euo pipefail

grace_minutes=10
created_by="hermes-board-follow-up"
authors=()
while [ $# -gt 0 ]; do
	case "$1" in
	--grace-minutes)
		grace_minutes="$2"
		shift 2
		;;
	--grace-minutes=*)
		grace_minutes="${1#*=}"
		shift
		;;
	--created-by)
		created_by="$2"
		shift 2
		;;
	--created-by=*)
		created_by="${1#*=}"
		shift
		;;
	-h | --help)
		cat <<'EOF'
Usage: hermes-board-follow-up [--grace-minutes N] [--created-by NAME] AUTHOR...

AUTHOR: authors whose comment after a block means the resume step owns the
card (e.g. tom claude).
EOF
		exit 0
		;;
	*)
		authors+=("$1")
		shift
		;;
	esac
done
grace_sec=$((grace_minutes * 60))
now=$(date +%s)

# The card itself must have a required-changes verdict; comments carry the
# machine-readable line, the blocked reason is the fallback.
verdict_of() {
	jq -r '
        ([.events[]? | select(.kind == "commented") | .payload.body // "" | split("\n")[] | select(test("VERDICT:"))] | last // "") as $line
        | if $line | test("required-changes") then "required-changes"
          elif $line | test("needs-tom") then "needs-tom"
          else
            (.events | sort_by(.created_at) | last | .payload.reason // "" | ascii_downcase) as $why
            | if $why | test("required change|not ready for test/pr") then "required-changes"
              elif $why | test("tom|needs input|question") then "needs-tom"
              else "needs-tom"
              end
          end'
}

for id in $(hermes kanban list --json | jq -r '.[] | select(.status == "blocked" or .status == "review") | .id'); do
	card=$(hermes kanban show "$id" --json) || continue

	blocked_at=$(jq -r '[.events[]? | select(.kind == "blocked")] | last | .created_at // empty' <<<"$card")
	[[ -n $blocked_at ]] || continue
	((blocked_at + grace_sec <= now)) || continue

	# The resume step owns cards a person has answered: newest comment since
	# the block by one of AUTHOR.
	latest_author=$(jq -r --argjson blocked "$blocked_at" '
        ([.events[]? | select(.kind == "commented" and .created_at > $blocked)] | sort_by(.created_at) | last | .payload.author) // ""' <<<"$card")
	if [[ -n $latest_author ]] && printf '%s\n' "${authors[@]}" | grep -qxF "$latest_author"; then
		continue
	fi

	verdict=$(verdict_of <<<"$card")
	[[ $verdict == "required-changes" ]] || continue

	# A chain already exists (comment marker): nothing to do.
	if jq -e --arg id "$id" '
        [.events[]? | select(.kind == "commented") | .payload.body // ""]
        | any(test("Follow-up chain created"))' <<<"$card" >/dev/null; then
		continue
	fi

	# Parents must exist and be all done.
	parents=$(jq -r '.task.parents // [] | if type == "array" then . else [] end | join(" ")' <<<"$card")
	[[ -n $parents ]] || continue
	parent_ok=true
	for p in $parents; do
		p_status=$(hermes kanban show "$p" --json 2>/dev/null | jq -r '.task.status // empty') || p_status=""
		[[ $p_status == "done" ]] || {
			parent_ok=false
			break
		}
	done
	[[ $parent_ok == true ]] || continue

	# Old test/PR child claimed/started: do not duplicate; page Tom.
	children=$(jq -r '.task.children // [] | if type == "array" then . else [] end | join(" ")' <<<"$card")
	claimed=""
	for c in $children; do
		c_status=$(hermes kanban show "$c" --json 2>/dev/null | jq -r '.task.status // empty') || c_status=""
		if [[ $c_status == "running" || $c_status == "claimed" ]]; then
			claimed="$c"
			break
		fi
	done
	if [[ -n $claimed ]]; then
		hermes kanban comment "$id" "auto-follow-up: not creating a chain — the old test/PR card $claimed is still running. Tom decides what to do with it; no cards were created." || true
		echo "follow-up chain for blocked review $id NOT created: old test/PR $claimed still claimed" >&2
		continue
	fi

	# Create the chain.
	assignee=$(jq -r '.task.assignee // "worker"' <<<"$card")
	project=$(jq -r '.task.project // empty' <<<"$card")
	topic=$(jq -r '.task.title' <<<"$card" | sed -E 's/^Review:[[:space:]]*//; s/[[:space:]]+$//')
	impl_key="rfb-$id-impl"
	rev_key="rfb-$id-rev"
	pr_key="rfb-$id-pr"

	impl_id=$(
		hermes kanban create "Follow-up: $topic" --assignee "$assignee" \
			${project:+--project "$project"} \
			--idempotency-key "$impl_key" --created-by "$created_by" \
			--body-file - --json <<EOF | jq -r '.id // .task.id // empty'
Follow-up work for review card $id (a required-changes verdict; its parent implement card is done).
Read that review card first (kanban_show $id): the findings are the acceptance criteria.
Keep the same branch as its parent implement card's work.
EOF
	) || {
		echo "follow-up chain for $id: could not create the implement card" >&2
		exit 1
	}
	[[ -n $impl_id ]] || {
		echo "follow-up chain for $id: could not create the implement card" >&2
		exit 1
	}

	rev_id=$(
		hermes kanban create "Review: $topic" --assignee "$assignee" \
			--parent "$impl_id" --idempotency-key "$rev_key" --created-by "$created_by" \
			--body-file - --json <<EOF | jq -r '.id // .task.id // empty'
Cold check of the follow-up implement card $impl_id (branch/worktree as in that card: read kanban_show first).
Old review card $id returned a required-changes verdict; this review is the second round.
EOF
	) || {
		echo "follow-up chain for $id: could not create the review card" >&2
		exit 1
	}
	[[ -n $rev_id ]] || {
		echo "follow-up chain for $id: could not create the review card" >&2
		exit 1
	}

	pr_id=$(
		hermes kanban create "Test and PR: $topic" --assignee "$assignee" \
			--parent "$rev_id" --idempotency-key "$pr_key" --created-by "$created_by" \
			--body-file - --json <<EOF | jq -r '.id // .task.id // empty'
Test step and then the pull request for the follow-up chain of review card $id (start from the follow-up implement card's branch; this card's parent is the fresh review card $rev_id).
EOF
	) || {
		echo "follow-up chain for $id: could not create the test/PR card" >&2
		exit 1
	}
	[[ -n $pr_id ]] || {
		echo "follow-up chain for $id: could not create the test/PR card" >&2
		exit 1
	}

	old_test=""
	for c in $children; do
		c_status=$(hermes kanban show "$c" --json 2>/dev/null | jq -r '.task.status // empty') || c_status=""
		[[ $c_status == "running" || $c_status == "claimed" ]] && continue
		old_test="$c"
		break
	done

	hermes kanban comment "$id" "Follow-up chain created: $impl_id -> $rev_id -> $pr_id. Superseded old test/PR: ${old_test:-none}; do not run it. The old review stays blocked as the record." || true
	if [[ -n $old_test ]]; then
		hermes kanban comment "$old_test" "Superseded by the follow-up chain $impl_id -> $rev_id -> $pr_id; do not run this card." || true
	fi

	echo "follow-up chain for $id: $impl_id -> $rev_id -> $pr_id"
done
