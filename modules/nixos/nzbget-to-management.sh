#!/usr/bin/env bash
# nzbget-to-management daemon: transcode every finished video in the input
# root with HandBrake. Config comes from the environment (INPUT_ROOT,
# TRANSCODE_DIR, FINAL_DIR, PRESET_FILE, PRESET_NAME, REGISTRY_FILE,
# SHARED_LOCK_PATH, MAX_ATTEMPTS, LOCK_FILE) set by the systemd service;
# see nzbget-to-management.nix for the service that sets it. Tools are
# expected on PATH.
#
# Behaviour per file:
#   - skipped while $TRANSCODE_DIR/<base>.inprogress exists (created by a
#     previous ungraceful pass);
#   - a per-input-path attempt counter lives at $TRANSCODE_DIR/<sha256-of-path>.attempts;
#     the counter is incremented and written BEFORE HandBrake starts, so an
#     interrupted run keeps its count. Quota exceeded (or reached on recovery)
#     the input is moved aside to $TRANSCODE_DIR/failed/ and logged loudly;
#   - on success the output moves to FINAL_DIR, the input is recorded in the
#     registry and the counter is removed.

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

	# Persist the attempt count before launching HandBrake: if the unit is
	# killed here, the saved count still reflects the interrupted attempt.
	local attempts=0
	[[ -f $attempts_file ]] && attempts=$(cat "$attempts_file")

	# Give up immediately (on recovery) for a file that already reached the
	# bound when a previous run was interrupted.
	if [[ $attempts -ge $MAX_ATTEMPTS ]]; then
		give_up "$input_file" "$filename" "$attempts"
		exec 201>&- || true
		return
	fi

	attempts=$((attempts + 1))
	echo "$attempts" >"$attempts_file"

	touch "$lock_file"

	echo "[INFO] Transcoding: $input_file → $output_file (attempt $attempts/$MAX_ATTEMPTS)"
	if HandBrakeCLI --preset-import-file "$PRESET_FILE" \
		--preset "$PRESET_NAME" \
		-i "$input_file" \
		-o "$output_file"; then

		echo "[INFO] Moving: $output_file → $final_file"
		mv "$output_file" "$final_file"
		mark_transcoded "$input_file"
		rm -f "$lock_file" "$attempts_file"
	else
		status=$?

		if [[ $status -eq 137 ]]; then
			# Killed by the kernel OOM killer: transient by definition. The saved
			# counter (already incremented above) and the systemd restart backoff
			# keep the daemon from spinning on the file.
			echo "[WARN] HandBrake killed by the kernel OOM killer (exit 137); keeping $input_file for a later retry (attempt $attempts/$MAX_ATTEMPTS)" >&2
		else
			echo "[ERROR] Transcoding failed (exit $status): $input_file (attempt $attempts/$MAX_ATTEMPTS)"
		fi

		if [[ $attempts -ge $MAX_ATTEMPTS ]]; then
			give_up "$input_file" "$filename" "$attempts"
		fi

		rm -f "$output_file" "$lock_file"
	fi

	if [[ -n $SHARED_LOCK_PATH ]]; then
		exec 201>&-
	fi

	# A failed encode whose input is kept for a retry waits before the next
	# file, after releasing the shared lock: the daemon survives a HandBrake
	# failure, so systemd's restart backoff never applies, and without this
	# the next pass retries after only the stability wait.
	if [[ $status -ne 0 && $attempts -lt $MAX_ATTEMPTS && $RETRY_DELAY -gt 0 ]]; then
		echo "[INFO] Waiting ${RETRY_DELAY}s after the failed encode before the next file"
		sleep "$RETRY_DELAY"
	fi
}

# Move an input aside to the failed dir (unique destination) and log loudly.
give_up() {
	local input_file="$1"
	local filename="$2"
	local attempts="$3"
	local failed_dir="$TRANSCODE_DIR/failed"
	mkdir -p "$failed_dir"
	local failed_file="$failed_dir/$filename"
	local n=0
	while [[ -e $failed_file ]]; do
		n=$((n + 1))
		failed_file="$failed_dir/${filename}.${n}"
	done
	echo "[ERROR] Giving up on $input_file after $attempts failed attempt(s); moving to $failed_file" >&2
	if [[ -e $input_file ]]; then
		mv "$input_file" "$failed_file"
	fi
	rm -f "$TRANSCODE_DIR/$(printf '%s' "$input_file" | sha256sum | cut -d' ' -f1).attempts"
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
		done
		pass=$((pass + 1))
		if [[ -n $MAX_PASSES && $pass -ge $MAX_PASSES ]]; then
			echo "[INFO] MAX_PASSES ($MAX_PASSES) reached; exiting"
			exit 0
		fi
	done
}

# Actually begin processing the files
process_files
