# Hold the board while another host runs its nightly model trial: nothing new
# starts from now until that trial is over. What it is for: hermes-trial-hold.nix.
#
# Usage: hermes-trial-hold HOST TRIAL_AT HOLD_MINUTES
#   HOST          runs the trial (model-trials.nix); asked over SSH
#   TRIAL_AT      when it starts there, e.g. 01:00
#   HOLD_MINUTES  the pause ends by itself after this
#
# Nothing queued on HOST, or no answer from it: no hold. A pause somebody else
# set is never changed or lifted, and a hold somebody lifts is not set again.
# TRIAL_HOLD_POLL and TRIAL_HOLD_MARGIN (seconds) are for the tests.
set -euo pipefail

host=$1 trial_at=$2 minutes=$3
poll=${TRIAL_HOLD_POLL:-60}
margin=${TRIAL_HOLD_MARGIN:-300}
reason="model trial on $host"
start=$(date +%s)
deadline=$((start + minutes * 60))
trial=$(date -d "$trial_at" +%s)
[ "$trial" -gt "$start" ] || trial=$(date -d "tomorrow $trial_at" +%s)

on_host() {
	ssh -n -o BatchMode=yes -o ConnectTimeout=10 "$host" "$1"
}
# Not "is-active": a trial that is waiting to start or putting the models back
# is neither active nor over.
over_there() {
	local state
	state=$(on_host "systemctl show -P ActiveState model-trials.service") || return 1
	[ "$state" = inactive ] || [ "$state" = failed ]
}
# This host's own trial needs the pause too, and leaves one it finds alone.
over_here() {
	local state
	state=$(systemctl show -P ActiveState model-trials.service)
	[ "$state" = inactive ] || [ "$state" = failed ]
}

if ! queued=$(on_host "ls /var/lib/ai-models/trials/queue"); then
	echo "$host does not answer; no hold"
	exit 0
fi
if ! grep -q '\.json$' <<<"$queued"; then
	echo "no trial is queued on $host; no hold"
	exit 0
fi

held=false
while [ "$(date +%s)" -lt "$deadline" ]; do
	if ! $held && ! hermes-board-pause --active >/dev/null; then
		left=$((deadline - $(date +%s)))
		hermes-board-pause "${left}s" "$reason"
		held=true
	fi
	if [ "$(date +%s)" -ge $((trial + margin)) ] && over_there && over_here; then
		break
	fi
	sleep "$poll"
done

case $(hermes-board-pause status) in
*"($reason)") hermes-board-pause off ;;
*) echo "no hold of ours to lift" ;;
esac
