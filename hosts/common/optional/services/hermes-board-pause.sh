# Pause the board: hermes-board-advance starts no new cards while it is paused.
#
# Usage: hermes-board-pause DURATION [REASON...]   pause for 90s, 30m, 5h or 2d
#        hermes-board-pause on [REASON...]          pause until resumed
#        hermes-board-pause off                     resume now
#        hermes-board-pause status                  say whether it is paused
#        hermes-board-pause --active                exit 0 if paused, 1 if not
#
# The pause is a file ($HERMES_BOARD_PAUSE_FILE): its first line is when it
# ends (seconds since the epoch, or "never"), the rest is the reason. Stopping
# hermes-board-advance.timer did the same job, but every deploy that touches
# Hermes starts the timer again, and cards were dispatched mid-pause three
# times on 2026-12-20. A file survives deploys and reboots. `--active`, which
# board-advance runs, deletes a pause that has ended. Writing needs the
# service user or root. HERMES_BOARD_PAUSE_NOW overrides the clock (tests).
set -euo pipefail

file=${HERMES_BOARD_PAUSE_FILE:?HERMES_BOARD_PAUSE_FILE is not set}
now=${HERMES_BOARD_PAUSE_NOW:-$(date +%s)}

usage() {
	echo "usage: hermes-board-pause DURATION|on [REASON...] | off | status | --active" >&2
	echo "       DURATION is a number with s, m, h or d, e.g. 30m or 5h" >&2
	exit 2
}

# The pause's end and reason, or "none" when there is no pause or it has ended.
read_pause() {
	until_line=none reason=
	[ -f "$file" ] || return 0
	until_line=$(head -n 1 "$file")
	reason=$(tail -n +2 "$file")
	case $until_line in
	never) ;;
	'' | *[!0-9]*)
		echo "hermes-board-pause: unreadable pause file $file; treating the board as paused" >&2
		until_line=never
		;;
	*) [ "$until_line" -gt "$now" ] || until_line=ended ;;
	esac
}

describe() {
	case $until_line in
	none | ended) echo "not paused" ;;
	never) echo "paused until resumed${reason:+ ($reason)}" ;;
	*) echo "paused until $(date -d "@$until_line" '+%F %H:%M %Z')${reason:+ ($reason)}" ;;
	esac
}

write_pause() { # $1 end, rest reason
	local end=$1
	shift
	local tmp
	tmp=$(mktemp "$file.XXXXXX")
	{
		echo "$end"
		[ $# -eq 0 ] || echo "$*"
	} >"$tmp"
	chmod 0644 "$tmp"
	mv -f "$tmp" "$file"
}

[ $# -gt 0 ] || usage
cmd=$1
shift
case $cmd in
--active)
	read_pause
	case $until_line in
	none) exit 1 ;;
	ended)
		rm -f "$file"
		exit 1
		;;
	*)
		describe
		exit 0
		;;
	esac
	;;
status)
	read_pause
	describe
	;;
off)
	rm -f "$file"
	echo "not paused"
	;;
on)
	write_pause never "$@"
	read_pause
	describe
	;;
*)
	if [[ $cmd =~ ^([0-9]+)([smhd])$ ]]; then
		n=${BASH_REMATCH[1]}
		case ${BASH_REMATCH[2]} in
		s) secs=$n ;;
		m) secs=$((n * 60)) ;;
		h) secs=$((n * 3600)) ;;
		d) secs=$((n * 86400)) ;;
		esac
		[ "$secs" -gt 0 ] || usage
		write_pause "$((now + secs))" "$@"
		read_pause
		describe
	else
		usage
	fi
	;;
esac
