#!/usr/bin/env bash
# stash-video-convert: transcode every file in the incoming dir. Config comes
# from the environment (STATE_DIR, INCOMING_DIR, TRANSCODING_DIR, FINISHED_DIR,
# ORIGINS_DIR, PRESET_FILE, PRESET_NAME); see stash-video-conversion.nix for the
# service that sets it. Tools (ffprobe, HandBrakeCLI) are expected on PATH.
#
# Behaviour: each incoming file is processed against its own sidecar record
# ($STATE_DIR/incoming-ids/<basename>) written by the fetch service before the
# download starts. A sidecar holds the file's scene ID on line 1 and the
# original's remote path on line 2. A sidecar is only ever used for that one
# file. The legacy current-video-id marker is only honoured when exactly one
# incoming file has no sidecar. Files without a usable ID are quarantined in a
# unique directory that keeps the sidecar (and so the origin record) for a
# human, never guessed and never silently deleted.
#
# Everything keyed by scene ID: the finished output file and the finished
# origin record. The intended sibling name (derived from the original's path)
# is used only by the upload service, never here.
#
# Retries: two counters per scene ID live in $STATE_DIR/attempts:
#   <id>             real encode failures (HandBrake exited non-zero with
#                    memory and disk to spare), bounded by MAX_ATTEMPTS;
#   <id>.interrupts  encodes cut short by something outside the file: the OOM
#                    killer (HandBrake alone, or the whole unit) or a full
#                    disk. Incremented and written BEFORE HandBrake starts, so
#                    a hard-killed unit still leaves the count behind, and put
#                    back when HandBrake returns with any other result.
#                    Bounded by MAX_INTERRUPTIONS so a file that always takes
#                    the host down cannot loop forever.
# Either bound reached, the input moves aside to $STATE_DIR/failed. Before an
# encode starts, available memory and free disk are checked against the
# optional floors (MIN_AVAILABLE_MEM_GB, MIN_FREE_DISK_GB); below them the
# cycle ends like a busy shared lock, with nothing counted, and the launcher
# timer resumes it later.

set -euo pipefail

STATE_DIR=${STATE_DIR:?STATE_DIR must be set}
INCOMING_DIR=${INCOMING_DIR:?INCOMING_DIR must be set}
TRANSCODING_DIR=${TRANSCODING_DIR:?TRANSCODING_DIR must be set}
FINISHED_DIR=${FINISHED_DIR:?FINISHED_DIR must be set}
COMPLETED_IDS="$STATE_DIR/completed.ids"
FAILED_IDS="$STATE_DIR/failed.ids"
CURRENT_VIDEO_ID="$STATE_DIR/current-video-id"
PRESET_FILE=${PRESET_FILE:?PRESET_FILE must be set}
PRESET_NAME=${PRESET_NAME:?PRESET_NAME must be set}
EMPTY_FLAG="$STATE_DIR/empty-incoming-flag"
ORIGINS_DIR=${ORIGINS_DIR:?ORIGINS_DIR must be set}
FINISHED_ORIGINS="$ORIGINS_DIR/finished"
SIDE_DIR="$STATE_DIR/incoming-ids"
PENDING_DIR="$STATE_DIR/pending"
QUAR_DIR="$STATE_DIR/quarantine"
FAILED_DIR="$STATE_DIR/failed"
ATTEMPTS_DIR="$STATE_DIR/attempts"
MAX_ATTEMPTS=${MAX_ATTEMPTS:-3}
MAX_INTERRUPTIONS=${MAX_INTERRUPTIONS:-20}
# Resource floors checked before each encode; empty disables the check.
# Memory is /proc/meminfo's MemAvailable; disk is the free space where the
# encode writes, which must also hold the input's size (an upper bound for
# the output).
MIN_AVAILABLE_MEM_GB=${MIN_AVAILABLE_MEM_GB:-}
MIN_FREE_DISK_GB=${MIN_FREE_DISK_GB:-}
MEMINFO_FILE=${MEMINFO_FILE:-/proc/meminfo}
# A failed encode that leaves less free space than this ran out of disk.
DISK_FULL_BYTES=${DISK_FULL_BYTES:-1073741824}
GIB=1073741824

free_disk_bytes() {
	df -B1 --output=avail "$TRANSCODING_DIR" | tail -n 1 | tr -d ' '
}

available_mem_bytes() {
	awk '/^MemAvailable:/ { print $2 * 1024; exit }' "$MEMINFO_FILE"
}

# Print why an encode of $1 should not start now, or nothing if it may.
resource_shortage() {
	local input_file="$1"
	if [[ -n $MIN_AVAILABLE_MEM_GB ]]; then
		local mem
		mem=$(available_mem_bytes)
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

# Move an input (and its sidecar) aside to the failed dir, record its ID as
# failed and clear its counters. Arguments: input file, sidecar, video ID,
# reason for the log.
give_up() {
	local input_file="$1" side_file="$2" video_id="$3" why="$4"
	local filename failed_file n=0
	filename=$(basename "$input_file")
	echo "[ERROR] Conversion of $filename gave up after $why" >&2
	failed_file="$FAILED_DIR/$filename"
	while [[ -e $failed_file ]]; do
		n=$((n + 1))
		failed_file="$FAILED_DIR/${filename}.${n}"
	done
	mkdir -p "$FAILED_DIR"
	mv "$input_file" "$failed_file"
	if [[ -f $side_file ]]; then
		# The sidecar carries the origin record; keep it in a metadata dir
		# named by the chosen failed file so it cannot clobber the video.
		mkdir -p "$FAILED_DIR/metadata"
		mv "$side_file" "$FAILED_DIR/metadata/$(basename "$failed_file")"
	fi
	echo "$video_id" >>"$FAILED_IDS"
	echo "[ERROR] Marked video ID $video_id as failed" >&2
	rm -f "$ATTEMPTS_DIR/$video_id" "$ATTEMPTS_DIR/$video_id.interrupts"
	if [[ $LEGACY_FALLBACK -eq 1 ]]; then
		rm -f "$CURRENT_VIDEO_ID"
	fi
}

mkdir -p "$TRANSCODING_DIR" "$FINISHED_DIR" "$SIDE_DIR" "$PENDING_DIR" "$QUAR_DIR" "$FINISHED_ORIGINS" "$FAILED_DIR" "$ATTEMPTS_DIR"

# Clean up abandoned staging files: an earlier run may have moved an encode
# into finished/ but been interrupted before renaming it into place. They are
# hidden files we create ourselves and never picked up by the upload service.
for staging in "$FINISHED_DIR"/.partial-*; do
	[[ -e $staging ]] || continue
	echo "[INFO] Removing abandoned staging file $staging"
	rm -f "$staging"
done

# Prune sidecars whose matching incoming file is gone (orphan from an
# interrupted run). They are never re-keyed to anything else.
for side in "$SIDE_DIR"/*; do
	[[ -e $side ]] || continue
	side_name=$(basename "$side")
	[[ -f "$INCOMING_DIR/$side_name" ]] || {
		echo "[INFO] Removing orphan sidecar $side_name"
		rm -f "$side"
	}
done

# Prune finished origin records whose finished output is gone.
for record in "$FINISHED_ORIGINS"/*; do
	[[ -e $record ]] || continue
	record_id=$(basename "$record")
	finished_match=''
	for f in "$FINISHED_DIR/$record_id".*; do
		[[ -f $f ]] && finished_match=$f && break
	done
	[[ -n $finished_match ]] || {
		echo "[INFO] Removing orphan finished origin record $record_id"
		rm -f "$record"
	}
done

# Finish recording per-file pending records: a previous run may have moved the
# encode to finished/ but stopped before recording the origin and completed ID.
# Finishing here, before upload can see the output, keeps the encode tied to
# the file it came from.
for pend in "$PENDING_DIR"/*; do
	[[ -e $pend ]] || continue
	pend_name=$(basename "$pend")
	pend_id=$(awk 'NR==1' "$pend" 2>/dev/null || true)
	pend_id=$(tr -d '[:space:]' <<<"$pend_id")
	pend_path=$(awk 'NR==2' "$pend" 2>/dev/null || true)
	# No finished output: the encode never reached finished/, so a crash happened
	# before the record could be made valid. Drop the record; the normal loop
	# below will process the incoming file normally.
	pend_finished=''
	if [[ -n $pend_id ]]; then
		for f in "$FINISHED_DIR/$pend_id".*; do
			[[ -f $f ]] && pend_finished=$f && break
		done
	fi
	if [[ -z $pend_id || -z $pend_finished ]]; then
		echo "[INFO] Dropping pending record $pend_name (no matching finished output)"
		rm -f "$pend"
		continue
	fi
	side="$SIDE_DIR/$pend_name"
	# Old-format pending records (pre-upgrade) carry only the ID; fall back to
	# the sidecar for the origin path.
	if [[ -z $pend_path && -f $side ]]; then
		pend_path=$(awk 'NR==2' "$side")
	fi
	if [[ -z $pend_path ]]; then
		echo "[WARN] Pending record $pend_name has no origin path; dropping it" >&2
		rm -f "$pend" "$side"
		continue
	fi
	printf '%s\n' "$pend_path" >"$FINISHED_ORIGINS/$pend_id"
	if ! grep -Fxq "$pend_id" "$COMPLETED_IDS" 2>/dev/null; then
		echo "$pend_id" >>"$COMPLETED_IDS"
	fi
	rm -f "$side" "$pend" "$ORIGINS_DIR/$pend_name"
	echo "[INFO] Recorded pending encode $pend_name (id $pend_id)"
done

# Check for files in incoming directory
shopt -s nullglob
FILES=("$INCOMING_DIR"/*)
shopt -u nullglob

if [[ ${#FILES[@]} -eq 0 ]]; then
	# Normal when fetch found nothing left to convert. The flag stops the
	# upload service from looping back into fetch; ExecStartPost still runs
	# the upload so anything already finished gets sent.
	echo "[INFO] Nothing to convert; ending this cycle after the upload"
	touch "$EMPTY_FLAG"
	exit 0
fi

# Serialise against any other pipeline using the same shared lock: when it
# is held, this cycle is a normal skip, not an error. The empty flag ends
# the cycle after the upload (the upload service must not loop back into
# fetch); the launcher timer resumes the cycle later. Nothing is touched
# and nothing is marked failed.
SHARED_LOCK_PATH=${SHARED_LOCK_PATH:-}
if [[ -n $SHARED_LOCK_PATH ]]; then
	exec 201>"$SHARED_LOCK_PATH"
	if ! flock -n 201; then
		echo "[INFO] Another transcoding pipeline holds the shared lock ($SHARED_LOCK_PATH); skipping this cycle"
		touch "$EMPTY_FLAG"
		exit 0
	fi
fi

# Clear empty flag if it exists
rm -f "$EMPTY_FLAG"

TOTAL_FILES=${#FILES[@]}

# Legacy current-video-id: exactly one incoming file, no sidecar, and the
# marker present - only this shape uses the legacy fallback. Retire the marker
# for every other batch (sidecar-backed, or ambiguous) so a later single-file
# recovery never adopts a stale ID.
SINGLE_FILE=''
[[ $TOTAL_FILES -eq 1 ]] && SINGLE_FILE=$(basename "${FILES[0]}")
LEGACY_FALLBACK=0
if [[ -n $SINGLE_FILE && ! -f "$SIDE_DIR/$SINGLE_FILE" && -f $CURRENT_VIDEO_ID ]]; then
	LEGACY_FALLBACK=1
fi
if [[ $LEGACY_FALLBACK -eq 0 ]]; then
	rm -f "$CURRENT_VIDEO_ID"
fi

# Process each file independently: a bad file must never abort the loop.
for input_file in "${FILES[@]}"; do
	if [[ ! -f $input_file ]]; then
		continue
	fi

	filename=$(basename "$input_file")
	side_file="$SIDE_DIR/$filename"

	# Resolve this file's video ID. A sidecar is the only trustworthy source;
	# the legacy marker is only honoured for a single sidecar-less file.
	VIDEO_ID=''
	if [[ -f $side_file ]]; then
		VIDEO_ID=$(head -n 1 "$side_file")
		VIDEO_ID=$(tr -d '[:space:]' <<<"$VIDEO_ID")
	elif [[ $LEGACY_FALLBACK -eq 1 ]]; then
		VIDEO_ID=$(tr -d '[:space:]' <"$CURRENT_VIDEO_ID")
	fi

	if [[ -z $VIDEO_ID ]]; then
		# Unresolved input: quarantine it in a unique directory, preserving the
		# sidecar so its origin record is not lost. Never guess.
		echo "[ERROR] $filename has no usable ID; quarantining it instead of guessing" >&2
		qdir=$(mktemp -d "$QUAR_DIR/.q.XXXXXX" 2>/dev/null) || qdir="$QUAR_DIR/unresolved-${filename}.$(date +%s).$$"
		mkdir -p "$qdir"
		mv "$input_file" "$qdir/$filename"
		# Sidecar shares the video's basename; keep it in a metadata/ subdir so
		# it never overwrites the input.
		if [[ -f $side_file ]]; then
			mkdir -p "$qdir/metadata"
			mv "$side_file" "$qdir/metadata/$(basename "$side_file")"
		fi
		rm -f "$CURRENT_VIDEO_ID"
		continue
	fi

	# Detect if the source file has subtitle streams. Isolated per file: a
	# failing probe must not abort the loop.
	if ! SUBTITLE_COUNT=$(ffprobe -v error -select_streams s -show_entries stream=index -of csv=p=0 "$input_file" 2>/dev/null | wc -l); then
		echo "[ERROR] ffprobe failed for $filename"
		echo "$VIDEO_ID" >>"$FAILED_IDS"
		echo "[INFO] Marked video ID $VIDEO_ID as failed"
		rm -f "$input_file"
		rm -f "$side_file"
		if [[ $LEGACY_FALLBACK -eq 1 ]]; then
			rm -f "$CURRENT_VIDEO_ID"
		fi
		continue
	fi

	# Choose output format based on subtitle presence. The finished output is
	# keyed by scene ID, not by the local file's name, so two sources with the
	# same basename never overwrite each other; the intended sibling name is
	# applied by the upload service at upload time.
	if [[ $SUBTITLE_COUNT -gt 0 ]]; then
		echo "[INFO] Detected $SUBTITLE_COUNT subtitle stream(s), using MKV format"
		final_file="$FINISHED_DIR/${VIDEO_ID}.av1.mkv"
		output_file="$TRANSCODING_DIR/${VIDEO_ID}.av1.mkv"
		FORMAT_ARG=(--format av_mkv)
	else
		echo "[INFO] No subtitles detected, using WebM format"
		final_file="$FINISHED_DIR/${VIDEO_ID}.webm"
		output_file="$TRANSCODING_DIR/${VIDEO_ID}.webm"
		FORMAT_ARG=(--format av_webm)
	fi

	# A stale output from an earlier run must not be presented as fresh output.
	rm -f "$output_file" "$final_file"

	attempts_file="$ATTEMPTS_DIR/$VIDEO_ID"
	interrupts_file="$ATTEMPTS_DIR/$VIDEO_ID.interrupts"
	attempts=$(read_count "$attempts_file")
	interrupts=$(read_count "$interrupts_file")

	# Give up immediately (on recovery) for an encode that already reached a
	# bound when a previous run was interrupted.
	if [[ $attempts -ge $MAX_ATTEMPTS || $interrupts -ge $MAX_INTERRUPTIONS ]]; then
		rm -f "$output_file"
		give_up "$input_file" "$side_file" "$VIDEO_ID" "$attempts failed attempt(s), $interrupts interruption(s)"
		continue
	fi

	# Not enough memory or disk right now: end the cycle like a busy shared
	# lock. Nothing is counted; the launcher timer resumes the cycle later.
	shortage=$(resource_shortage "$input_file")
	if [[ -n $shortage ]]; then
		echo "[INFO] Not starting $filename: $shortage; ending this cycle"
		touch "$EMPTY_FLAG"
		break
	fi

	# Persist the interruption count before launching HandBrake: if the unit
	# is killed (OOM) mid-encode, the saved count reflects it, and it is put
	# back below for any outcome that is not an interruption.
	echo "$((interrupts + 1))" >"$interrupts_file"

	echo "[INFO] Converting: $input_file -> $output_file (failed attempts $attempts/$MAX_ATTEMPTS, interruptions $interrupts/$MAX_INTERRUPTIONS)"

	if HandBrakeCLI --preset-import-file "$PRESET_FILE" \
		--preset "$PRESET_NAME" \
		"${FORMAT_ARG[@]}" \
		-i "$input_file" \
		-o "$output_file"; then

		echo "[INFO] Conversion successful, moving to finished directory"

		# Finish recording the finished origin record before the encode reaches
		# finished/, so an interruption between move and record is recoverable:
		# write the pending entry (ID + origin together) first, then the move.
		origin_path=''
		if [[ -f $side_file ]]; then
			origin_path=$(awk 'NR==2' "$side_file")
		fi
		# Legacy in-flight input (sidecar-less, single-file fallback): carry
		# the pre-upgrade origin record over.
		if [[ -z $origin_path && -f "$ORIGINS_DIR/$filename" ]]; then
			origin_path=$(cat "$ORIGINS_DIR/$filename")
		fi
		pend_record="$PENDING_DIR/$filename"
		{
			printf '%s\n' "$VIDEO_ID"
			printf '%s\n' "$origin_path"
		} >"$pend_record"

		# Stage the encode at a hidden path in finished/ first: a cross-filesystem
		# mv interrupted mid-copy would otherwise leave a partial file under the
		# final name, which recovery would mark complete and upload. The rename
		# from the hidden staging path is a same-directory atomic rename.
		stage_ext=${final_file##*.}
		stage_file="$FINISHED_DIR/.partial-${filename}.${stage_ext}"
		mv "$output_file" "$stage_file"
		mv "$stage_file" "$final_file"
		rm -f "$input_file"

		# Finish recording the finished origin record from the pending entry,
		# then remove the sidecar and the legacy record.
		if [[ -f $side_file ]]; then
			rm -f "$side_file"
		fi
		rm -f "$ORIGINS_DIR/$filename"
		if [[ -n $origin_path ]]; then
			printf '%s\n' "$origin_path" >"$FINISHED_ORIGINS/$VIDEO_ID"
		fi

		# Mark as completed - only this file's ID, never a shared one.
		echo "$VIDEO_ID" >>"$COMPLETED_IDS"
		echo "[INFO] Marked video ID $VIDEO_ID as completed"
		rm -f "$attempts_file" "$interrupts_file"

		rm -f "$pend_record"
		if [[ $LEGACY_FALLBACK -eq 1 ]]; then
			rm -f "$CURRENT_VIDEO_ID"
		fi
	else
		code=$?

		if [[ $code -eq 137 ]]; then
			# Killed by the kernel OOM killer: memory ran short because of
			# something else on the host, not because of the file.
			interrupts=$((interrupts + 1))
			echo "[WARN] HandBrake killed by the kernel OOM killer (exit 137); keeping $input_file for a later retry (interruption $interrupts/$MAX_INTERRUPTIONS, not a failed attempt)" >&2
		elif [[ $(free_disk_bytes) -lt $DISK_FULL_BYTES ]]; then
			# Measured before the partial output is removed: the disk filled up.
			interrupts=$((interrupts + 1))
			echo "[WARN] Conversion stopped with the disk full (exit $code); keeping $input_file for a later retry (interruption $interrupts/$MAX_INTERRUPTIONS, not a failed attempt)" >&2
		else
			echo "$interrupts" >"$interrupts_file"
			attempts=$((attempts + 1))
			echo "$attempts" >"$attempts_file"
			echo "[ERROR] Conversion failed (exit $code) for $filename (failed attempt $attempts/$MAX_ATTEMPTS)" >&2
		fi
		if [[ $attempts -lt $MAX_ATTEMPTS && $interrupts -lt $MAX_INTERRUPTIONS ]]; then
			# A kept input is retried by the launcher timer, not straight away:
			# the flag ends this convert -> upload -> fetch cycle after the
			# upload, so a failing file can't use up its attempts in one go.
			touch "$EMPTY_FLAG"
			rm -f "$output_file"
			continue
		fi

		# A bound reached: move the input aside to the failed dir and log
		# loudly. Files without a sidecar still move aside; an
		# unresolved-origin file is already quarantined above, not here.
		rm -f "$output_file"
		give_up "$input_file" "$side_file" "$VIDEO_ID" "$attempts failed attempt(s), $interrupts interruption(s)"
	fi
done

echo "[INFO] All conversions complete"
