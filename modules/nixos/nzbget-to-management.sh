#!/usr/bin/env bash
# nzbget-to-management daemon: transcode every finished video in the input
# root with HandBrake. Config comes from the environment (INPUT_ROOT,
# TRANSCODE_DIR, FINAL_DIR, PRESET_FILE, PRESET_NAME, REGISTRY_FILE,
# SHARED_LOCK_PATH, MAX_ATTEMPTS, MAX_INTERRUPTIONS, MIN_AVAILABLE_MEM_GB,
# MIN_FREE_DISK_GB, LOCK_FILE) set by the systemd service; see
# nzbget-to-management.nix for the service that sets it. Tools are expected
# on PATH.
#
# Behaviour per file:
#   - skipped while $TRANSCODE_DIR/<base>.inprogress exists (created by a
#     previous ungraceful pass);
#   - not started while available memory or free disk is below the
#     configured floor: the pass ends and the daemon waits RESOURCE_WAIT
#     seconds, without counting anything against the file;
#   - two per-input-path counters live in $TRANSCODE_DIR, keyed by the sha256
#     of the path:
#       <key>.attempts      real encode failures (HandBrake exited non-zero
#                           with memory and disk to spare), bounded by
#                           MAX_ATTEMPTS;
#       <key>.interrupts    encodes cut short by something outside the file:
#                           the OOM killer (HandBrake alone, or the whole
#                           unit) or a full disk. It is incremented and
#                           written BEFORE HandBrake starts, so a hard-killed
#                           daemon still leaves the count behind, and is put
#                           back when HandBrake returns with any other
#                           result. Bounded by MAX_INTERRUPTIONS so a file
#                           that always takes the host down cannot loop
#                           forever.
#     Either bound reached (or found reached on recovery), the input is
#     moved aside to $TRANSCODE_DIR/failed/ and logged loudly;
#   - on success the output moves to FINAL_DIR, the input is recorded in the
#     registry and both counters are removed.

set -euo pipefail

INPUT_ROOT=${INPUT_ROOT:?INPUT_ROOT must be set}
TRANSCODE_DIR=${TRANSCODE_DIR:?TRANSCODE_DIR must be set}
FINAL_DIR=${FINAL_DIR:?FINAL_DIR must be set}
PRESET_FILE=${PRESET_FILE:?PRESET_FILE must be set}
PRESET_NAME=${PRESET_NAME:?PRESET_NAME must be set}
REGISTRY_FILE=${REGISTRY_FILE:?REGISTRY_FILE must be set}
SHARED_LOCK_PATH=${SHARED_LOCK_PATH:-}
UNPACKING_DIR_NAME=${UNPACKING_DIR_NAME:-_unpack}
MAX_ATTEMPTS=${MAX_ATTEMPTS:-3}
MAX_INTERRUPTIONS=${MAX_INTERRUPTIONS:-20}
# Resource floors checked before each encode; empty disables the check.
# Memory is /proc/meminfo's MemAvailable; disk is the free space where the
# encode writes, which must also hold the input's size (an upper bound for
# the output).
MIN_AVAILABLE_MEM_GB=${MIN_AVAILABLE_MEM_GB:-}
MIN_FREE_DISK_GB=${MIN_FREE_DISK_GB:-}
MEMINFO_FILE=${MEMINFO_FILE:-/proc/meminfo}
# Seconds to wait when a floor is not met before looking again.
RESOURCE_WAIT=${RESOURCE_WAIT:-300}
# A failed encode that leaves less free space than this ran out of disk.
DISK_FULL_BYTES=${DISK_FULL_BYTES:-1073741824}
# Seconds to wait after a failed encode that will be retried.
RETRY_DELAY=${RETRY_DELAY:-300}
# Bounded pass count for the regression test (and the inotify wait). Unset
# in production: the daemon waits forever for new files.
MAX_PASSES=${MAX_PASSES:-}

mkdir -p "$(dirname "$REGISTRY_FILE")"
touch "$REGISTRY_FILE"

# Only allow one instance at a time. LOCK_FILE is overridable so offline
# tests can own a fixture-local lock instead of the production one.
LOCKFILE=${LOCK_FILE:-/tmp/transcode_daemon.lock}
exec 200>"$LOCKFILE"
flock -n 200 || exit 0

# Stale .inprogress lock: the daemon was hard-killed (MemoryMax/OOM cgroup)
# between touch and cleanup, leaving the per-file lock behind. The daemon
# lock held here guarantees no other daemon instance is running, so the old
# daemon is dead: every lock left behind is stale by definition. Remove them
# once at startup; locks created after startup are still honoured by the
# per-file skip below.
rm -f "$TRANSCODE_DIR"/*.inprogress

echo "Starting transcoding daemon..."

GIB=1073741824

free_disk_bytes() {
	df -B1 --output=avail "$TRANSCODE_DIR" | tail -n 1 | tr -d ' '
}

available_mem_bytes() {
	awk '/^MemAvailable:/ { print $2 * 1024; exit }' "$MEMINFO_FILE"
}

# Set by transcode_video when a resource floor is not met; process_files
# then ends the pass and waits.
RESOURCES_SHORT=0

# Print why an encode of $1 should not start now, or nothing if it may.
resource_shortage() {
	local input_file="$1"
	if [[ -n $MIN_AVAILABLE_MEM_GB ]]; then
		local mem
		# A missing awk used to leave this empty, and the arithmetic below
		# treated that as 0 GiB, so the daemon waited forever.
		mem=$(available_mem_bytes || true)
		if [[ -z $mem ]]; then
			echo "could not read available memory"
			return
		fi
		if [[ $mem -lt $((MIN_AVAILABLE_MEM_GB * GIB)) ]]; then
			echo "available memory $((mem / GIB)) GiB is below ${MIN_AVAILABLE_MEM_GB} GiB"
			return
		fi
	fi
	if [[ -n $MIN_FREE_DISK_GB ]]; then
		local free need
		free=$(free_disk_bytes)
		need=$(($(stat -c%s "$input_file") + MIN_FREE_DISK_GB * GIB))
		if [[ $free -lt $need ]]; then
			echo "free disk $((free / GIB)) GiB is below the $((need / GIB)) GiB this encode needs"
			return
		fi
	fi
}

read_count() {
	if [[ -f $1 ]]; then cat "$1"; else echo 0; fi
}

transcode_video() {
	local input_file="$1"
	local filename
	filename="$(basename "$input_file")"
	local base_name
	base_name="${filename%.*}"
	local output_file="$TRANSCODE_DIR/$base_name.webm"
	local final_file="$FINAL_DIR/$base_name.webm"
	local lock_file="$TRANSCODE_DIR/$base_name.inprogress"
	# Key the per-file attempt counter by the full input path, not the
	# basename: recursive discovery can find two files with the same stem.
	local attempts_key
	attempts_key=$(printf '%s' "$input_file" | sha256sum | cut -d' ' -f1)
	local attempts_file="$TRANSCODE_DIR/$attempts_key.attempts"
	local interrupts_file="$TRANSCODE_DIR/$attempts_key.interrupts"
	local status=0

	if [[ -e $lock_file ]]; then
		echo "[WARN] Skipping in-progress: $input_file"
		return
	fi

	# Serialise against any other pipeline using the same shared lock: skip
	# (not proceed) rather than double-book memory.
	if [[ -n $SHARED_LOCK_PATH ]]; then
		exec 201>"$SHARED_LOCK_PATH"
		if ! flock -n 201; then
			echo "[INFO] Another transcoding pipeline holds the shared lock; will retry next pass"
			exec 201>&-
			sleep 30
			return
		fi
	fi

	local attempts interrupts
	attempts=$(read_count "$attempts_file")
	interrupts=$(read_count "$interrupts_file")

	# Give up immediately (on recovery) for a file that already reached a
	# bound when a previous run was interrupted.
	if [[ $attempts -ge $MAX_ATTEMPTS || $interrupts -ge $MAX_INTERRUPTIONS ]]; then
		give_up "$input_file" "$filename" "$attempts failed attempt(s), $interrupts interruption(s)"
		exec 201>&- || true
		return
	fi

	local shortage
	shortage=$(resource_shortage "$input_file")
	if [[ -n $shortage ]]; then
		echo "[INFO] Not starting $input_file: $shortage; waiting ${RESOURCE_WAIT}s"
		RESOURCES_SHORT=1
		exec 201>&- || true
		return
	fi

	# Persist the interruption count before launching HandBrake: if the unit
	# is killed (OOM) mid-encode, the saved count reflects it, and it is put
	# back below for any outcome that is not an interruption.
	echo "$((interrupts + 1))" >"$interrupts_file"

	touch "$lock_file"

	echo "[INFO] Transcoding: $input_file → $output_file (failed attempts $attempts/$MAX_ATTEMPTS, interruptions $interrupts/$MAX_INTERRUPTIONS)"
	if HandBrakeCLI --preset-import-file "$PRESET_FILE" \
		--preset "$PRESET_NAME" \
		-i "$input_file" \
		-o "$output_file"; then

		echo "[INFO] Moving: $output_file → $final_file"
		mv "$output_file" "$final_file"
		mark_transcoded "$input_file"
		rm -f "$lock_file" "$attempts_file" "$interrupts_file"
	else
		status=$?

		if [[ $status -eq 137 ]]; then
			# Killed by the kernel OOM killer: memory ran short because of
			# something else on the host, not because of the file.
			interrupts=$((interrupts + 1))
			echo "[WARN] HandBrake killed by the kernel OOM killer (exit 137); keeping $input_file for a later retry (interruption $interrupts/$MAX_INTERRUPTIONS, not a failed attempt)" >&2
		elif [[ $(free_disk_bytes) -lt $DISK_FULL_BYTES ]]; then
			# Measured before the partial output is removed: the disk filled up.
			interrupts=$((interrupts + 1))
			echo "[WARN] Transcoding stopped with the disk full (exit $status); keeping $input_file for a later retry (interruption $interrupts/$MAX_INTERRUPTIONS, not a failed attempt)" >&2
		else
			echo "$interrupts" >"$interrupts_file"
			attempts=$((attempts + 1))
			echo "$attempts" >"$attempts_file"
			echo "[ERROR] Transcoding failed (exit $status): $input_file (failed attempt $attempts/$MAX_ATTEMPTS)"
		fi

		rm -f "$output_file" "$lock_file"

		if [[ $attempts -ge $MAX_ATTEMPTS || $interrupts -ge $MAX_INTERRUPTIONS ]]; then
			give_up "$input_file" "$filename" "$attempts failed attempt(s), $interrupts interruption(s)"
		fi
	fi

	if [[ -n $SHARED_LOCK_PATH ]]; then
		exec 201>&-
	fi

	# A failed encode whose input is kept for a retry waits before the next
	# file, after releasing the shared lock: the daemon survives a HandBrake
	# failure, so systemd's restart backoff never applies, and without this
	# the next pass retries after only the stability wait.
	if [[ $status -ne 0 && $attempts -lt $MAX_ATTEMPTS && $interrupts -lt $MAX_INTERRUPTIONS && $RETRY_DELAY -gt 0 ]]; then
		echo "[INFO] Waiting ${RETRY_DELAY}s after the failed encode before the next file"
		sleep "$RETRY_DELAY"
	fi
}

# Move an input aside to the failed dir (unique destination) and log loudly.
give_up() {
	local input_file="$1"
	local filename="$2"
	local why="$3"
	local failed_dir="$TRANSCODE_DIR/failed"
	mkdir -p "$failed_dir"
	local failed_file="$failed_dir/$filename"
	local n=0
	while [[ -e $failed_file ]]; do
		n=$((n + 1))
		failed_file="$failed_dir/${filename}.${n}"
	done
	echo "[ERROR] Giving up on $input_file after $why; moving to $failed_file" >&2
	if [[ -e $input_file ]]; then
		mv "$input_file" "$failed_file"
	fi
	local key
	key=$(printf '%s' "$input_file" | sha256sum | cut -d' ' -f1)
	rm -f "$TRANSCODE_DIR/$key.attempts" "$TRANSCODE_DIR/$key.interrupts"
}

is_already_transcoded() {
	grep -Fxq "$1" "$REGISTRY_FILE"
}

mark_transcoded() {
	echo "$1" >>"$REGISTRY_FILE"
}

wait_for_stability() {
	local file="$1"
	local prev_size=0
	local size=1
	local wait_secs=${STABILITY_WAIT_SECS:-5}

	while [[ $prev_size -ne $size ]]; do
		prev_size="$size"
		sleep "$wait_secs"
		size=$(stat -c%s "$file")
	done
}

process_files() {
	local pass=0
	while true; do
		# Find finished video files, excluding _unpack directories and
		# hidden dirs/files below the root. -mindepth 1 exempts only the
		# starting directory from the prune: the root must be treated as a
		# literal pathname, not a find -path glob (a root like .queue[1]
		# would prune itself, and a root like queue* would exempt its
		# hidden subdirs from the prune).
		mapfile -t files < <(find "$INPUT_ROOT" -mindepth 1 \
			\( -type d -name '.*' \) -prune \
			-o -type f \( -iname '*.mp4' -o -iname '*.mkv' \) \
			-not -path "*/$UNPACKING_DIR_NAME/*" \
			! -name '.*' \
			-print | sort)

		if [[ ${#files[@]} -eq 0 ]]; then
			if [[ -n $MAX_PASSES ]]; then
				echo "[INFO] No videos to process; MAX_PASSES reached, exiting"
				exit 0
			fi
			echo "[INFO] No videos to process. Waiting for changes..."
			# Wait for filesystem changes
			inotifywait -r -e create,move,close_write "$INPUT_ROOT"
			continue
		fi

		for file in "${files[@]}"; do
			if is_already_transcoded "$file"; then
				echo "[INFO] Already transcoded (registry): $file"
				continue
			fi

			wait_for_stability "$file"
			transcode_video "$file"
			if [[ $RESOURCES_SHORT -eq 1 ]]; then
				# Every later file would hit the same floor: end the pass.
				break
			fi
		done
		if [[ $RESOURCES_SHORT -eq 1 ]]; then
			RESOURCES_SHORT=0
			sleep "$RESOURCE_WAIT"
		fi
		pass=$((pass + 1))
		if [[ -n $MAX_PASSES && $pass -ge $MAX_PASSES ]]; then
			echo "[INFO] MAX_PASSES ($MAX_PASSES) reached; exiting"
			exit 0
		fi
	done
}

# Actually begin processing the files
process_files
