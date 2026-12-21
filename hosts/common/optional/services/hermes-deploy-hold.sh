# shellcheck shell=bash
# hermes-deploy-hold: confirm a comin deploy that is waiting for confirmation
# (deployConfirmer "auto") as soon as it can't interrupt a Hermes card.
#
# A running card's worker lives in hermes-agent.service's cgroup, so only a
# restart of that unit kills it, and a switch restarts a unit only when its
# unit file changes (its restart triggers are part of the file). So:
#   - the waiting generation leaves every unit in HOLD_UNITS unchanged:
#     confirm now (most deploys: nothing waits on the board);
#   - otherwise confirm once no card is running (hermes-cards-running
#     prints how many are), and comin confirms after its own deadline.
# Before 2026-12-21 every deploy waited for an empty board, which on a busy
# board meant the full 30 minutes even for changes Hermes never saw.
#
# Environment: HOLD_UNITS (space-separated unit names, required),
# CURRENT_SYSTEM (default /run/current-system). Needs comin, jq and
# hermes-cards-running on PATH. Any failure to read state means "wait".
set -euo pipefail

: "${HOLD_UNITS:?HOLD_UNITS must name the units whose restart interrupts cards}"
current=${CURRENT_SYSTEM:-/run/current-system}

reason=""
# The generation comin built last. While one waits for confirmation it is
# that one; a newer build still in progress has no output yet, so it waits.
if status=$(comin status --json 2>/dev/null); then
	new=$(jq -r '.builder.generation.out_path // empty' <<<"$status" 2>/dev/null || true)
	if [ -n "$new" ] && [ -e "$new" ]; then
		same=true
		for unit in $HOLD_UNITS; do
			# A unit missing from either side reads as changed: wait.
			if [ ! -e "$new/etc/systemd/system/$unit" ] || [ ! -e "$current/etc/systemd/system/$unit" ] ||
				[ "$(readlink -f "$new/etc/systemd/system/$unit")" != "$(readlink -f "$current/etc/systemd/system/$unit")" ]; then
				same=false
				break
			fi
		done
		$same && reason="it restarts none of $HOLD_UNITS"
	fi
fi

if [ -z "$reason" ]; then
	running=$(hermes-cards-running) || exit 0
	[ "$running" = 0 ] || exit 0
	reason="no card running"
fi

out=$(comin confirmation accept)
case $out in
*accepted*) echo "$out: $reason" ;;
esac
