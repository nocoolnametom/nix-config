#!/usr/bin/env bash
# Hermes board advance: reclaim cards orphaned by a restart, sync ready
# worktrees, then dispatch ready cards within hard, per-model-host caps —
# and bounded routine triage.
#
# Caps and mappings are injected by Nix (services.hermes-system.autoDispatch)
# as environment variables, with defaults so the script is testable standalone:
#   BOARD_ADVANCE_MAX_RUNNING          global cap on running cards (default 3)
#   BOARD_ADVANCE_PER_HOST_CAPS_JSON  {"<host>": <cap>, ...} (default {"barliman":2,"bill":1})
#   BOARD_ADVANCE_PROFILE_HOSTS_JSON  {"<profile>": "<host>", ...} (default: worker->barliman)
#   BOARD_ADVANCE_MAX_ACTIONS_PER_RUN per-run action budget (default 3)
#   BOARD_ADVANCE_MAX_ACTIONS_PER_DAY per-day action budget (default 10)
#   BOARD_ADVANCE_STATE log file for every action (default ~/.hermes/board-advance.log)
#   BOARD_ADVANCE_NTFY  ntfy topic to page the owner on cap-reached findings (default: none)
#
# Reclaim keeps pre-existing behavior: a running card whose latest run ended
# with a `worker_lost` event stays "running" with no worker, so it is
# commented and reclaimed first. Ready cards are started only within the caps;
# created-blocked cards wait for the main profile or Tom to release them.
# No merges, pushes, deploys, restarts, card creation or secrets anywhere.
set -euo pipefail

BOARD_ADVANCE_MAX_RUNNING="${BOARD_ADVANCE_MAX_RUNNING:-3}"
BOARD_ADVANCE_MAX_ACTIONS_PER_RUN="${BOARD_ADVANCE_MAX_ACTIONS_PER_RUN:-3}"
BOARD_ADVANCE_MAX_ACTIONS_PER_DAY="${BOARD_ADVANCE_MAX_ACTIONS_PER_DAY:-10}"
if [ -z "${BOARD_ADVANCE_PER_HOST_CAPS_JSON:-}" ]; then
	BOARD_ADVANCE_PER_HOST_CAPS_JSON='{"barliman":2,"bill":1}'
fi
if [ -z "${BOARD_ADVANCE_PROFILE_HOSTS_JSON:-}" ]; then
	BOARD_ADVANCE_PROFILE_HOSTS_JSON='{"worker":"barliman"}'
fi
BOARD_ADVANCE_STATE="${BOARD_ADVANCE_STATE:-$HOME/.hermes/board-advance.log}"
BOARD_ADVANCE_NTFY="${BOARD_ADVANCE_NTFY:-}"

LOCK="/tmp/hermes-board-advance.$(id -u).lock"
exec 9>"$LOCK"
flock -n 9 || {
	echo "hermes-board-advance: another instance is running; skipping"
	exit 0
}

TODAY="$(date +%F)"

# log one action (never budgeted): fast-forwards only
log_sync() {
	mkdir -p "$(dirname "$BOARD_ADVANCE_STATE")"
	jq -cn --arg ts "$(date -Iseconds)" --arg card "$1" --arg action "$2" --arg reason "$3" \
		'{ts:$ts, card:$card, action:$action, reason:$reason}' >>"$BOARD_ADVANCE_STATE"
}

# one budgeted action (comment/dispatch/close/reclaim-comment)
actions=0
log_action() {
	mkdir -p "$(dirname "$BOARD_ADVANCE_STATE")"
	jq -cn --arg ts "$(date -Iseconds)" --arg card "$1" --arg action "$2" --arg reason "$3" \
		'{ts:$ts, card:$card, action:$action, reason:$reason}' >>"$BOARD_ADVANCE_STATE"
}
day_actions() {
	[ -f "$BOARD_ADVANCE_STATE" ] || {
		echo 0
		return
	}
	jq -c --arg d "$TODAY" 'select(.action != "sync" and (.ts|startswith($d)))' \
		"$BOARD_ADVANCE_STATE" | jq -crs 'length'
}
budget_ok() {
	[ "$actions" -lt "$BOARD_ADVANCE_MAX_ACTIONS_PER_RUN" ] && [ "$(day_actions)" -lt "$BOARD_ADVANCE_MAX_ACTIONS_PER_DAY" ]
}

page() {
	[ -n "$BOARD_ADVANCE_NTFY" ] || return 0
	# user:pass -> Basic auth, anything else -> Bearer (same convention as
	# hermes-board-watch; the header goes through a file descriptor, not argv,
	# so the secret never shows up in ps). An empty line adds no header.
	authhdr=""
	case "${NTFY_TOKEN:-}" in
	"") ;;
	*:*) authhdr="Authorization: Basic $(printf '%s' "$NTFY_TOKEN" | base64 -w0)" ;;
	*) authhdr="Authorization: Bearer $NTFY_TOKEN" ;;
	esac
	if ! curl -fsS --max-time 30 -o /dev/null -H "Title: Hermes board advance" \
		-H @<(printf '%s\n' "$authhdr") \
		--data-binary "$(head -c 3500 <<<"$1")" "$BOARD_ADVANCE_NTFY"; then
		echo "hermes-board-advance: ntfy publish failed; findings are only in the journal" >&2
	fi
}

safe_comment() {
	local card="$1" body="$2"
	if ! budget_ok; then
		return 1
	fi
	hermes kanban comment --author operator "$card" "$body" || {
		echo "hermes-board-advance: comment on $card failed" >&2
		return 1
	}
	actions=$((actions + 1))
	log_action "$card" "comment" "$body"
	return 0
}

# ---- host resolution ------------------------------------------------------
# Model override wins: "bill.*" -> bill; "barliman.*" or an Inkling name ->
# barliman; anything else -> unknown. Else the assignee profile's declared
# host; an unmapped profile -> unknown (never guessed).
host_of() {
	local json="$1"
	jq -r --argjson p "$BOARD_ADVANCE_PROFILE_HOSTS_JSON" '
    if .model_override then
      ( .model_override
        | if startswith("bill.") then "bill"
          elif startswith("barliman.") or contains("Inkling") then "barliman"
          else "unknown" end )
    else
      ( .assignee as $a | $p[$a] // "unknown" )
    end' <<<"$json"
}

# Human hold: the card's own comments or events name Tom, or say the card is
# held / blocked-by-Tom. Held cards are never actioned or closed.
human_hold() {
	local id="$1"
	local text
	text=$(hermes kanban show "$id" --json 2>/dev/null |
		jq -r '(.comments[]? | "\(.author // "") \(.body // "")"), (.events[]? | .reason // "")' \
			2>/dev/null || true)
	printf '%s' "$text" | grep -qiE '\btom\b|held|hold|blocked.?by.?tom'
}

# ---- reclaim ----------------------------------------------------------------
board=$(hermes kanban list --json) || {
	echo "hermes-board-advance: hermes kanban list failed" >&2
	exit 2
}

for id in $(jq -r '.[] | select(.status == "running") | .id' <<<"$board"); do
	card=$(hermes kanban show "$id" --json) || continue
	if jq -e '(.runs[-1] // {}) as $run
      | $run.status == "running"
        and any(.events[]; .kind == "worker_lost" and .run_id == $run.id)' \
		<<<"$card" >/dev/null 2>&1; then
		[ "$(jq '.children | length' <<<"$card")" -gt 0 ] && continue
		if human_hold "$id"; then
			echo "hermes-board-advance: $id held; not reclaimed"
			continue
		fi
		run=$(jq -r '.runs[-1].id' <<<"$card")
		safe_comment "$id" \
			"board-advance: run $run lost its worker (Hermes restarted, e.g. a deploy); reclaimed so it starts again." || true
		if hermes kanban reclaim "$id"; then
			actions=$((actions + 1))
			log_action "$id" "reclaim" "worker_lost reclaim"
			echo "reclaimed $id (run $run: worker_lost)"
		else
			echo "hermes-board-advance: reclaim of $id failed" >&2
		fi
	fi
done

board=$(hermes kanban list --json) || {
	echo "hermes-board-advance: hermes kanban list failed after reclaim" >&2
	exit 2
}

# ---- priority drift ---------------------------------------------------
# The queue order is single-owner: only the lead profile edits priority.
# The declared order is the last priorities snapshot (per card id) kept in
# the state file: a card whose priority moved without a reorder request in
# its thread is a silent override and pages the owner. A card the lead just
# reordered with an explicit reorder comment is recorded, not paged.
priorities_state=$(
	if [ -f "$BOARD_ADVANCE_STATE" ]; then
		jq -c 'select(has("priorities")) | .priorities' "$BOARD_ADVANCE_STATE" 2>/dev/null | tail -1
	else
		echo '{}'
	fi
)
drift=""
new_priorities='{}'
for id in $(jq -r '.[] | select(.status == "ready" or .status == "running" or .status == "blocked") | .id' <<<"$board"); do
	prio=$(jq -r --arg id "$id" '.[] | select(.id == $id) | .priority // 0' <<<"$board")
	old=$(jq -r --arg id "$id" '.[$id] // -1' <<<"${priorities_state:-'{}'}" 2>/dev/null || true)
	old="${old:--1}"

	if [ "$old" != "-1" ] && [ "$old" != "$prio" ]; then
		comments=$(hermes kanban show "$id" --json | jq -r '.comments[]?.body // empty')
		if ! grep -qiE "reorder|priority|queue" <<<"$comments"; then
			drift+="priority for $id changed $old -> $prio with no reorder request (single-owner queue)"$'\n'
		fi
	fi
	new_priorities=$(jq -c --arg id "$id" --argjson p "$prio" '. + {($id): $p}' <<<"$new_priorities")
done

# ---- worktree sync for ready cards ------------------------------------------
declare -A SKIP_REASON=()
while IFS=$'\t' read -r id path; do
	[ -n "$id" ] || continue
	if [ -z "$path" ] || [ ! -d "$path" ]; then
		SKIP_REASON[$id]="missing worktree"
		continue
	fi
	if ! git -C "$path" fetch origin --quiet 2>/dev/null; then
		SKIP_REASON[$id]="fetch failed"
		continue
	fi
	if [ -n "$(git -C "$path" status --porcelain 2>/dev/null)" ]; then
		SKIP_REASON[$id]="dirty worktree"
		continue
	fi
	if [ "$(git -C "$path" rev-parse HEAD)" = "$(git -C "$path" rev-parse origin/main)" ]; then
		continue
	fi
	if git -C "$path" merge-base --is-ancestor HEAD origin/main 2>/dev/null; then
		git -C "$path" merge --ff-only origin/main --quiet
		log_sync "$id" "sync" "fast-forwarded to origin/main"
		echo "fast-forwarded $id ($path)"
		continue
	fi
	SKIP_REASON[$id]="needs reconcile"
done < <(jq -r '.[] | select(.status == "ready") | "\(.id)\t\(.workspace_path // "")"' <<<"$board")

# Routine comments for skipped ready cards (skipped worktrees, held cards and
# out-of-budget comments stay silent).
for id in "${!SKIP_REASON[@]}"; do
	human_hold "$id" && {
		echo "hermes-board-advance: $id held; skipping worktree finding"
		continue
	}
	safe_comment "$id" \
		"board-advance: ${SKIP_REASON[$id]} — leaving it alone; needs reconcile or a hand-off." || true
done

# ---- dispatch ----------------------------------------------------------------
# A ready card is dispatchable when not skipped, not held, host is known, and
# its host has free capacity. dry-run verifies dispatch's own pick against
# that set before the real run; a mismatch refuses and pages.
running_cards=$(jq -c '[.[] | select(.status == "running")]' <<<"$board")
running_count=$(jq 'length' <<<"$running_cards")
running_by_host=$(jq -c --argjson p "$BOARD_ADVANCE_PROFILE_HOSTS_JSON" '[.[] | {id: .id, host: (if .model_override then (if .model_override|startswith("bill.") then "bill" elif ( .model_override|startswith("barliman.") or contains("Inkling") ) then "barliman" else "unknown" end) else (.assignee as $a | $p[$a] // "unknown") end)}]' <<<"$running_cards")

allowed_ids=()
while IFS=$'\t' read -r id; do
	[ -n "$id" ] || continue
	[ -n "${SKIP_REASON[$id]:-}" ] && continue
	card=$(jq -c --arg id "$id" '.[] | select(.id == $id)' <<<"$board")
	human_hold "$id" && {
		echo "hermes-board-advance: $id held; not dispatched"
		continue
	}
	host=$(host_of "$card")
	if [ "$host" = unknown ]; then
		safe_comment "$id" \
			"board-advance: no model-host mapping for this card — not dispatched; add a model/profile row to the declared mapping." || true
		continue
	fi
	cap=$(jq --arg h "$host" --argjson c "$BOARD_ADVANCE_PER_HOST_CAPS_JSON" '$c[$h] // 0' <<<"{}")
	used=$(jq --arg h "$host" '[.[] | select(.host == $h)] | length' <<<"$running_by_host")
	if [ "$used" -ge "$cap" ]; then
		echo "hermes-board-advance: $id: $host at cap ($used/$cap); not dispatched"
		continue
	fi
	allowed_ids+=("$id")
	# Optimistic reservation: the card counts against its host until dispatch.
	running_by_host=$(jq -c --arg id "$id" --arg h "$host" '. + [{id:$id, host:$h}]' <<<"$running_by_host")
done < <(jq -r '.[] | select(.status == "ready") | .id' <<<"$board")

findings=""
dispatched_ids=""
allowed_count=${#allowed_ids[@]}
global_free=$((BOARD_ADVANCE_MAX_RUNNING - running_count))
if [ "$allowed_count" -gt 0 ] && [ "$global_free" -gt 0 ]; then
	n=$((allowed_count < global_free ? allowed_count : global_free))
	dry=$(hermes kanban dispatch --dry-run --max "$n" || true)
	spawn_ids=$(sed -n 's/^  - \(t_[0-9a-f]*\).*/\1/p' <<<"$dry")
	bad=""
	for id in $spawn_ids; do
		case " ${allowed_ids[*]} " in
		*" $id "*) ;;
		*) bad="$bad $id" ;;
		esac
	done
	if [ -n "$bad" ]; then
		echo "hermes-board-advance: dispatch refused; dry-run picked outside the allowed set:$bad"
		findings+="dispatch refused ($bad)"$'\n'
	elif ! budget_ok; then
		findings+="dispatch stopped (action budget reached)"$'\n'
	else
		hermes kanban dispatch --max "$n" || {
			echo "hermes-board-advance: dispatch failed" >&2
			findings+="dispatch failed"$'\n'
		}
		actions=$((actions + 1))
		dispatched_ids=$(tr '\n' ' ' <<<"$spawn_ids")
		log_action "-" "dispatch" "$(tr '\n' ' ' <<<"$spawn_ids")"
		echo "dispatched: $(tr '\n' ' ' <<<"$spawn_ids")"
	fi
fi

# ---- duplicate close ----------------------------------------------------------
for id in $(jq -r '.[] | select(.status == "ready" or .status == "blocked") | .id' <<<"$board"); do
	budget_ok || break
	case " $dispatched_ids " in
	*" $id "*) continue ;;
	esac
	human_hold "$id" && continue
	list_card=$(jq -c --arg id "$id" '.[] | select(.id == $id)' <<<"$board")
	card=$(hermes kanban show "$id" --json) || continue
	[ "$(jq '.children | length' <<<"$card")" -gt 0 ] && continue
	title=$(jq -r '.title // ""' <<<"$list_card" | tr -d ' \n')
	assignee=$(jq -r '.assignee // ""' <<<"$list_card")
	[ -z "$title" ] && continue
	twin=$(jq -r --arg t "$title" --arg a "$assignee" '
    .[]
    | select((.title | gsub("\\s+"; "")) == $t)
    | select((.assignee // "") == $a)
    | select(.status == "done" or .status == "completed")
    | .id' <<<"$board" | head -1)
	[ -z "$twin" ] && continue
	ws=$(jq -r '.workspace_path // ""' <<<"$list_card")
	ws_twin=$(jq -r --arg id "$twin" '[.[] | select(.id == $id)][0].workspace_path // ""' <<<"$board")
	# same workspace, or same run series (same parent) with no workspace
	if [ -n "$ws" ]; then
		[ "$ws" != "$ws_twin" ] && continue
	else
		twin_parents=$(hermes kanban show "$twin" --json | jq -S 'sort_by(.id)')
		this_parents=$(jq -S 'sort_by(.id)' <<<"$card")
		[ "$this_parents" != "$twin_parents" ] && continue
		[ "$(jq 'length' <<<"$this_parents")" -gt 0 ] || continue
	fi
	hermes kanban archive "$id" --reason "board-advance: exact duplicate of completed twin $twin (same title/assignee/workspace)" || {
		echo "hermes-board-advance: archive of $id failed" >&2
		continue
	}
	actions=$((actions + 1))
	log_action "$id" "archive" "exact duplicate of completed twin $twin"
	echo "archived $id (duplicate of $twin)"
done

# ---- findings ------------------------------------------------------------------
# Cards that stayed ready and were not dispatched and not skipped-with-comment:
# they were either held, at-cap, or unmapped. Page the owner once when that
# leaves real work undone; nothing to page when all ready cards were handled.
lifted=""
for id in $(jq -r '.[] | select(.status == "ready") | .id' <<<"$board"); do
	host=$(host_of "$(jq -c --arg id "$id" '.[] | select(.id == $id)' <<<"$board")")
	if [ "$host" = unknown ]; then
		if [ -z "${SKIP_REASON[$id]:-}" ] && ! human_hold "$id"; then
			# never actioned this run (nothing commented it): page it
			lifted="$lifted $id"
		fi
		continue
	fi
	if [ -z "${SKIP_REASON[$id]:-}" ] && ! human_hold "$id"; then
		shifted=0
		for cand in "${allowed_ids[@]}"; do
			[ "$cand" = "$id" ] && shifted=1 && break
		done
		[ "$shifted" = 1 ] && continue # dispatched this run
		lifted="$lifted $id"
	fi
done

mkdir -p "$(dirname "$BOARD_ADVANCE_STATE")"
jq -cn --arg ts "$(date -Iseconds)" --argjson p "$new_priorities" \
	'{ts:$ts, priorities:$p}' >>"$BOARD_ADVANCE_STATE"

page_findings=""
[ -n "$findings" ] && page_findings="$page_findings$findings"
[ -n "$drift" ] && page_findings="$page_findings$drift"
if [ -n "$page_findings" ]; then
	echo "board-advance:"
	printf '%s\n' "$page_findings"
	page "$page_findings"
elif [ -n "$lifted" ]; then
	echo "board-advance: ready card(s) not dispatched ($lifted) — at cap, unmapped or out of budget"
	page "board-advance: ready card(s) not dispatched ($lifted) — at cap, unmapped or out of budget"
fi
exit 0
