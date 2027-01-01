# shellcheck shell=bash
# hermes-pebble-inbox-declare: make the Hermes Routine that hermes-pebble-inbox.nix
# declares, without undoing what the owner changed in the Hermes app.
#
#   - no Routine of that name, and none made before: create it
#   - none, but one was made before: the owner deleted it; leave it deleted
#     (to get it back: delete $STATE_DIR/declared-prompt, start this unit)
#   - it exists: update its prompt if Nix's changed and the app's did not
#
# jobs.json is only read here. It also holds each Routine's running state, so
# every change goes through `hermes cron`.
#
# Environment: HERMES_HOME, STATE_DIR, JOB_NAME, SCHEDULE, SCRIPT (a name in
# $HERMES_HOME/scripts), PROMPT_FILE. Needs hermes and jq on PATH.
set -euo pipefail

: "${HERMES_HOME:?}" "${STATE_DIR:?}" "${JOB_NAME:?}" "${SCHEDULE:?}" "${SCRIPT:?}" "${PROMPT_FILE:?}"

declared=$STATE_DIR/declared-prompt # the prompt this script last wrote
jobs=$HERMES_HOME/cron/jobs.json
mkdir -p "$STATE_DIR"
prompt=$(cat "$PROMPT_FILE")

job="" # stays empty before Hermes's first Routine
if [ -e "$jobs" ]; then
	job=$(jq -c --arg name "$JOB_NAME" '[.jobs[] | select(.name == $name)] | first // empty' "$jobs")
fi

if [ -z "$job" ]; then
	if [ -e "$declared" ]; then
		echo "\"$JOB_NAME\" was deleted in Hermes; leaving it deleted"
		exit 0
	fi
	hermes cron create "$SCHEDULE" "$prompt" --name "$JOB_NAME" --deliver inbox \
		--script "$SCRIPT" --skill pebble-scout
elif [ "$(jq -r .prompt <<<"$job")" = "$prompt" ]; then
	echo "\"$JOB_NAME\" is up to date"
elif [ -e "$declared" ] && [ "$(jq -r .prompt <<<"$job")" = "$(cat "$declared")" ]; then
	hermes cron edit "$(jq -r .id <<<"$job")" --prompt "$prompt"
else
	echo "\"$JOB_NAME\" has a prompt changed in Hermes; leaving it"
	exit 0
fi
printf '%s\n' "$prompt" >"$declared"
