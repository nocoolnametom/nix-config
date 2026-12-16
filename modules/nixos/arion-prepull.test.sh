#!/usr/bin/env bash
# Test for arion-prepull.sh: pulls happen before any restart, and the unit is
# restarted only when it runs an older compose file.
#
# Usage: bash modules/nixos/arion-prepull.test.sh
#
# Runs offline in a temporary directory with fake `docker` and `systemctl`
# first on PATH. The "running unit" is a real sleep process started with
# ARION_PREBUILT in its environment, so the script's /proc lookup is real.
set -euo pipefail

script=$(cd "$(dirname "$0")" && pwd)/arion-prepull.sh
tmp=$(mktemp -d)
trap 'kill "${sleeper:-}" 2>/dev/null || true; rm -rf "$tmp"' EXIT
mkdir "$tmp/bin"

cat >"$tmp/bin/docker" <<'EOF'
#!/usr/bin/env bash
echo "docker $*" >>"$LOG"
[ "${FAIL_PULL:-}" = 1 ] && exit 1
exit 0
EOF
cat >"$tmp/bin/systemctl" <<'EOF'
#!/usr/bin/env bash
case "$1" in
  show) echo "$FAKE_PID" ;;
  restart) echo "systemctl $*" >>"$LOG" ;;
  *) echo "unexpected systemctl $*" >&2; exit 1 ;;
esac
EOF
chmod +x "$tmp/bin/docker" "$tmp/bin/systemctl"
export PATH="$tmp/bin:$PATH" LOG="$tmp/log"

ARION_PREBUILT=/nix/store/old-compose.yaml sleep 300 &
sleeper=$!

failures=0
check() { # name expected-exit expected-log pid [env...]
	local name=$1 want_rc=$2 want_log=$3 pid=$4 rc=0
	shift 4
	: >"$LOG"
	env FAKE_PID="$pid" "$@" bash "$script" arion-demo.service /nix/store/new-compose.yaml img:a img:b \
		>"$tmp/out" 2>&1 || rc=$?
	if [ "$rc" = "$want_rc" ] && [ "$(cat "$LOG")" = "$want_log" ]; then
		echo "ok   $name"
	else
		echo "FAIL $name (exit $rc, want $want_rc)"
		echo "--- log:"
		cat "$LOG"
		echo "--- want:"
		echo "$want_log"
		echo "--- output:"
		cat "$tmp/out"
		failures=$((failures + 1))
	fi
}

pulls=$'docker pull --quiet img:a\ndocker pull --quiet img:b'

check "older compose file: pull, then restart" 0 \
	"$pulls"$'\nsystemctl restart arion-demo.service' "$sleeper"
check "pull fails: old container left running" 1 "docker pull --quiet img:a" "$sleeper" FAIL_PULL=1
check "unit not running: pull only" 0 "$pulls" 0

kill "$sleeper"
ARION_PREBUILT=/nix/store/new-compose.yaml sleep 300 &
sleeper=$!
check "already on the new compose file: pull only" 0 "$pulls" "$sleeper"

if [ "$failures" -ne 0 ]; then
	echo "$failures failing"
	exit 1
fi
echo "all passed"
