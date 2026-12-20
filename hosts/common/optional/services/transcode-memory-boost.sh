#!/usr/bin/env bash
# transcode-memory-boost: give a running encode more memory while ComfyUI is idle.
#
# The transcoder units (nzbget-to-management, stash-video-convert) are capped
# so an encode never fills memory beside ComfyUI (hosts/smeagol: 2026-12-18
# hang). Some 8K sources need more than that cap. While ComfyUI's queue has
# been empty for IDLE_SECONDS and an encode is running, this asks ComfyUI to
# unload its models (POST /free: 30.4 -> 17.6 GB on 2026-12-20) and raises the
# units' MemoryHigh/MemoryMax to what is actually free, less RESERVE_GIB, at
# most CEILING_GIB, but only while exactly one encode runs. As soon as ComfyUI has work (or can't be asked), the caps
# go back to the base, which kills an encode above it: ComfyUI wins, as with
# the plain caps.
#
# Each pass is one check (`--once`) or a loop every POLL_SECONDS; `--restore`
# puts the base caps back (the service's ExecStopPost). State (when
# the queue went idle, whether the caps are raised) lives in STATE_DIR.
#
# Environment: UNITS (space separated), BASE_HIGH, BASE_MAX (e.g. 28G, 29G),
# COMFYUI_URL, IDLE_SECONDS (120), RESERVE_GIB (6), CEILING_GIB (48),
# POLL_SECONDS (5), STATE_DIR, MEMINFO (/proc/meminfo).
set -uo pipefail

UNITS=${UNITS:?UNITS must be set}
BASE_HIGH=${BASE_HIGH:?BASE_HIGH must be set}
BASE_MAX=${BASE_MAX:?BASE_MAX must be set}
COMFYUI_URL=${COMFYUI_URL:-http://127.0.0.1:8188}
IDLE_SECONDS=${IDLE_SECONDS:-120}
RESERVE_GIB=${RESERVE_GIB:-6}
CEILING_GIB=${CEILING_GIB:-48}
POLL_SECONDS=${POLL_SECONDS:-5}
STATE_DIR=${STATE_DIR:?STATE_DIR must be set}
MEMINFO=${MEMINFO:-/proc/meminfo}
GIB=$((1024 * 1024 * 1024))

mkdir -p "$STATE_DIR"

set_caps() { # high max reason
	local unit
	[ "$(cat "$STATE_DIR/caps" 2>/dev/null)" = "$1 $2" ] && return 0
	for unit in $UNITS; do
		systemctl set-property --runtime "$unit" "MemoryHigh=$1" "MemoryMax=$2" ||
			echo "could not set $unit's caps to $1/$2" >&2
	done
	echo "$1 $2" >"$STATE_DIR/caps"
	echo "caps $1/$2: $3"
}

encode_usage() { # "<bytes the transcoder units use> <units encoding (>= 1 GiB)>"
	local unit total=0 busy=0 used
	for unit in $UNITS; do
		used=$(systemctl show -p MemoryCurrent --value "$unit" 2>/dev/null)
		[[ $used =~ ^[0-9]+$ ]] || continue
		total=$((total + used))
		[ "$used" -lt "$GIB" ] || busy=$((busy + 1))
	done
	echo "$total $busy"
}

check() {
	local now queue used busy avail cap current
	now=$(date +%s)
	if ! queue=$(curl -fsS -m 3 "$COMFYUI_URL/queue" 2>/dev/null) ||
		! jq -e '(.queue_running | length) == 0 and (.queue_pending | length) == 0' <<<"$queue" >/dev/null 2>&1; then
		rm -f "$STATE_DIR/idle-since" "$STATE_DIR/freed"
		set_caps "$BASE_HIGH" "$BASE_MAX" "ComfyUI busy or unreachable"
		return
	fi
	[ -f "$STATE_DIR/idle-since" ] || echo "$now" >"$STATE_DIR/idle-since"
	read -r used busy <<<"$(encode_usage)"
	if [ "$busy" -eq 0 ]; then
		set_caps "$BASE_HIGH" "$BASE_MAX" "no encode running"
		return
	fi
	# The raised cap applies to every unit, so two encodes could each grow to
	# it and fill memory together. The shared lock normally prevents that.
	if [ "$busy" -gt 1 ]; then
		set_caps "$BASE_HIGH" "$BASE_MAX" "more than one encode running"
		return
	fi
	[ $((now - $(cat "$STATE_DIR/idle-since"))) -ge "$IDLE_SECONDS" ] || return 0
	if [ ! -f "$STATE_DIR/freed" ]; then
		curl -fsS -m 30 -X POST -H 'Content-Type: application/json' \
			-d '{"unload_models": true, "free_memory": true}' "$COMFYUI_URL/free" >/dev/null 2>&1 &&
			echo "asked ComfyUI to unload its models"
		touch "$STATE_DIR/freed"
		return # measure what is free on the next pass
	fi
	avail=$(awk '/^MemAvailable:/ { print $2 * 1024 }' "$MEMINFO")
	cap=$(((used + avail) / GIB - RESERVE_GIB))
	[ "$cap" -le "$CEILING_GIB" ] || cap=$CEILING_GIB
	if [ "$cap" -le "${BASE_MAX%G}" ]; then
		set_caps "$BASE_HIGH" "$BASE_MAX" "not enough free memory to raise"
		return
	fi
	# Already raised and within a GiB of it: keep the cap, or free memory
	# moving across a GiB boundary flips it every few seconds.
	current=$(cat "$STATE_DIR/caps" 2>/dev/null)
	current=${current#* }
	current=${current%G}
	if [[ $current =~ ^[0-9]+$ ]] && [ "$current" -gt "${BASE_MAX%G}" ] &&
		[ "$cap" -gt $((current - 2)) ] && [ "$cap" -lt $((current + 2)) ]; then
		return
	fi
	set_caps "$((cap - 1))G" "${cap}G" "ComfyUI idle, encode running"
}

if [ "${1:-}" = --restore ]; then # the service's ExecStopPost
	rm -f "$STATE_DIR/caps" "$STATE_DIR/idle-since" "$STATE_DIR/freed"
	set_caps "$BASE_HIGH" "$BASE_MAX" "stopping"
	exit 0
fi
if [ "${1:-}" = --once ]; then
	check
	exit 0
fi
rm -f "$STATE_DIR/caps" "$STATE_DIR/idle-since" "$STATE_DIR/freed"
set_caps "$BASE_HIGH" "$BASE_MAX" "starting"
while :; do
	check
	sleep "$POLL_SECONDS"
done
