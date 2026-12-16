#!/usr/bin/env bash
# Pull an arion project's images while its current container keeps running,
# then restart the project's unit if it is running an older compose file.
#
# Usage: arion-prepull UNIT COMPOSE_FILE IMAGE...
#
# UNIT is the arion systemd unit (arion-<project>.service) and COMPOSE_FILE
# the compose file the current configuration wants it to run. Arion's unit
# passes its compose file to `arion up` in ARION_PREBUILT, so the running
# process's environment says which one it was started with.
set -euo pipefail

if [ "$#" -lt 3 ]; then
	echo "usage: arion-prepull UNIT COMPOSE_FILE IMAGE..." >&2
	exit 2
fi
unit=$1
desired=$2
shift 2

for image in "$@"; do
	echo "pulling $image"
	docker pull --quiet "$image"
done

pid=$(systemctl show --property MainPID --value "$unit")
if [ -z "$pid" ] || [ "$pid" = 0 ]; then
	echo "$unit is not running; it will use the pulled images when it starts"
	exit 0
fi

running=$(tr '\0' '\n' <"/proc/$pid/environ" | sed -n 's/^ARION_PREBUILT=//p')
if [ "$running" = "$desired" ]; then
	echo "$unit already runs $desired"
	exit 0
fi

echo "restarting $unit (${running:-unknown compose file} -> $desired)"
systemctl restart "$unit"
