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

	# Persist the attempt count before launching HandBrake: if the unit is
	# killed mid-encode, the saved count still reflects the interrupted attempt.
	attempts_file="$ATTEMPTS_DIR/$VIDEO_ID"
	attempts=0
	[[ -f $attempts_file ]] && attempts=$(cat "$attempts_file")

	# Give up immediately (on recovery) for an encode that already reached the
	# bound when a previous run was interrupted.
	if [[ $attempts -ge $MAX_ATTEMPTS ]]; then
		echo "[ERROR] Conversion of $filename already failed $attempts attempt(s); giving up" >&2
		rm -f "$output_file"
		failed_file="$FAILED_DIR/$filename"
		n=0
		while [[ -e $failed_file ]]; do
			n=$((n + 1))
			failed_file="$FAILED_DIR/${filename}.${n}"
		done
		mkdir -p "$FAILED_DIR"
		mv "$input_file" "$failed_file"
		if [[ -f $side_file ]]; then
			mkdir -p "$FAILED_DIR/metadata"
			mv "$side_file" "$FAILED_DIR/metadata/$(basename "$failed_file")"
		fi
		echo "$VIDEO_ID" >>"$FAILED_IDS"
		rm -f "$attempts_file"
		if [[ $LEGACY_FALLBACK -eq 1 ]]; then
			rm -f "$CURRENT_VIDEO_ID"
		fi
		continue
	fi

	attempts=$((attempts + 1))
	echo "$attempts" >"$attempts_file"

	echo "[INFO] Converting: $input_file -> $output_file (attempt $attempts/$MAX_ATTEMPTS)"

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
		rm -f "$ATTEMPTS_DIR/$VIDEO_ID"

		rm -f "$pend_record"
		if [[ $LEGACY_FALLBACK -eq 1 ]]; then
			rm -f "$CURRENT_VIDEO_ID"
		fi
	else
		code=$?

		# Killed by the kernel OOM killer: transient by definition; the saved
		# counter (already incremented before the encode) keeps the retry bound
		# across restarts. Either way, an encode that has reached the attempt
		# bound gives up below.
		if [[ $code -eq 137 ]]; then
			echo "[WARN] HandBrake killed by the kernel OOM killer (exit 137); keeping $input_file for a later retry (attempt $attempts/$MAX_ATTEMPTS)" >&2
		elif [[ $attempts -lt $MAX_ATTEMPTS ]]; then
			echo "[ERROR] Conversion failed (exit $code) for $filename; keeping it for a later retry (attempt $attempts/$MAX_ATTEMPTS)" >&2
		fi
		if [[ $attempts -lt $MAX_ATTEMPTS ]]; then
			# A kept input is retried by the launcher timer, not straight away:
			# the flag ends this convert -> upload -> fetch cycle after the
			# upload, so a failing file can't use up its attempts in one go.
			touch "$EMPTY_FLAG"
			rm -f "$output_file"
			continue
		fi

		# Give up after MAX_ATTEMPTS: move the input aside to the failed dir
		# and log loudly. Files without a sidecar still move aside; an
		# unresolved-origin file is already quarantined above, not here.
		rm -f "$output_file"
		if [[ $code -eq 137 ]]; then
			echo "[ERROR] HandBrake OOM-killed $filename after $attempts attempts; giving up" >&2
		else
			echo "[ERROR] Conversion of $filename failed after $attempts attempts; giving up" >&2
		fi
		failed_file="$FAILED_DIR/$filename"
		n=0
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
		echo "$VIDEO_ID" >>"$FAILED_IDS"
		echo "[ERROR] Marked video ID $VIDEO_ID as failed (gave up after $attempts attempts)" >&2
		rm -f "$attempts_file"
		if [[ $LEGACY_FALLBACK -eq 1 ]]; then
			rm -f "$CURRENT_VIDEO_ID"
		fi
	fi
done

echo "[INFO] All conversions complete"
