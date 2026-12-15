#!/usr/bin/env bash
# stash-video-convert: transcode every file in the incoming dir. Config comes
# from the environment (STATE_DIR, INCOMING_DIR, TRANSCODING_DIR, FINISHED_DIR,
# ORIGINS_DIR, PRESET_FILE, PRESET_NAME); see stash-video-conversion.nix for the
# service that sets it. Tools (ffprobe, HandBrakeCLI) are expected on PATH.
#
# Behaviour: each incoming file is processed against its own sidecar record
# ($STATE_DIR/incoming-ids/<basename>) written by the fetch service before the
# download starts. A sidecar is only ever used for that one file. The legacy
# current-video-id file is only honoured when exactly one incoming file has no
# sidecar and no current-video-id is needed otherwise. Files without a known
# id are quarantined, never guessed and never silently deleted.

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
SIDE_DIR="$STATE_DIR/incoming-ids"
QUAR_DIR="$STATE_DIR/quarantine"

mkdir -p "$TRANSCODING_DIR" "$FINISHED_DIR" "$SIDE_DIR" "$QUAR_DIR"

# Prune sidecars and origin records whose matching file is gone (orphan from
# an interrupted run). They are never re-keyed to anything else.
for side in "$SIDE_DIR"/*; do
	[[ -e $side ]] || continue
	side_name=$(basename "$side")
	[[ -f "$INCOMING_DIR/$side_name" ]] || {
		echo "[INFO] Removing orphan sidecar $side_name"
		rm -f "$side"
	}
done

for record in "$ORIGINS_DIR"/*; do
	[[ -e $record ]] || continue
	record_name=$(basename "$record")
	[[ -f "$FINISHED_DIR/$record_name" || -f "$INCOMING_DIR/$record_name" ]] || {
		echo "[INFO] Removing orphan origin record $record_name"
		rm -f "$record"
	}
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

# Clear empty flag if it exists
rm -f "$EMPTY_FLAG"

TOTAL_FILES=${#FILES[@]}

# Remove the input/output records for one file. Never fails the script.
cleanup_file() {
	rm -f "$SIDE_DIR/$1"
	if [[ -f "$ORIGINS_DIR/$1" ]]; then
		rm -f "$ORIGINS_DIR/$1"
	fi
}

# Process each file independently: a bad file must never abort the loop.
for input_file in "${FILES[@]}"; do
	if [[ ! -f $input_file ]]; then
		continue
	fi

	filename=$(basename "$input_file")
	base_name="${filename%.*}"
	side_file="$SIDE_DIR/$filename"

	# Resolve this file's video ID. A sidecar is the only trustworthy source.
	# Legacy: exactly one incoming file, no sidecar -> use current-video-id as
	# before. Anything else ambiguous is quarantined, never guessed.
	VIDEO_ID=""
	if [[ -f $side_file ]]; then
		VIDEO_ID=$(cat "$side_file")
	elif [[ $TOTAL_FILES -eq 1 && -f $CURRENT_VIDEO_ID ]]; then
		VIDEO_ID=$(cat "$CURRENT_VIDEO_ID")
	fi

	if [[ -z $VIDEO_ID && $TOTAL_FILES -gt 1 ]]; then
		echo "[ERROR] $filename has no per-file ID sidecar ($TOTAL_FILES files waiting); quarantining it instead of guessing" >&2
		mv "$input_file" "$QUAR_DIR/"
		cleanup_file "$filename"
		continue
	fi

	# The legacy current-video-id is only meaningful for one single-file run;
	# it must never be shared or reused across files.
	LEGACY_FALLBACK=0
	if [[ ! -f $side_file ]] && [[ $TOTAL_FILES -eq 1 && -f $CURRENT_VIDEO_ID ]]; then
		LEGACY_FALLBACK=1
	fi

	# Detect if the source file has subtitle streams. Isolated per file: a
	# failing probe must not abort the loop.
	if ! SUBTITLE_COUNT=$(ffprobe -v error -select_streams s -show_entries stream=index -of csv=p=0 "$input_file" 2>/dev/null | wc -l); then
		echo "[ERROR] ffprobe failed for $filename"
		if [[ -n $VIDEO_ID ]]; then
			echo "$VIDEO_ID" >>"$FAILED_IDS"
			echo "[INFO] Marked video ID $VIDEO_ID as failed"
			rm -f "$input_file"
		else
			# Unknown ID: move the file somewhere safe for a human to look at.
			echo "[ERROR] Unknown video ID for $filename; quarantining $input_file" >&2
			mv "$input_file" "$QUAR_DIR/"
		fi
		cleanup_file "$filename"
		if [[ $LEGACY_FALLBACK -eq 1 ]]; then
			rm -f "$CURRENT_VIDEO_ID"
		fi
		continue
	fi

	# Choose output format based on subtitle presence
	if [[ $SUBTITLE_COUNT -gt 0 ]]; then
		echo "[INFO] Detected $SUBTITLE_COUNT subtitle stream(s), using MKV format"
		output_file="$TRANSCODING_DIR/$base_name.av1.mkv"
		final_file="$FINISHED_DIR/$base_name.av1.mkv"
		FORMAT_ARG=(--format av_mkv)
	else
		echo "[INFO] No subtitles detected, using WebM format"
		output_file="$TRANSCODING_DIR/$base_name.webm"
		final_file="$FINISHED_DIR/$base_name.webm"
		FORMAT_ARG=(--format av_webm)
	fi

	# The converted file is uploaded next to the original, so it must never
	# take the original's name (a source that is already .webm).
	if [[ "$(basename "$final_file")" == "$filename" ]]; then
		ext="${final_file##*.}"
		output_file="$TRANSCODING_DIR/$base_name.av1.$ext"
		final_file="$FINISHED_DIR/$base_name.av1.$ext"
	fi

	# A stale output from an earlier run must not be presented as fresh output.
	rm -f "$output_file"

	echo "[INFO] Converting: $input_file -> $output_file"

	if HandBrakeCLI --preset-import-file "$PRESET_FILE" \
		--preset "$PRESET_NAME" \
		"${FORMAT_ARG[@]}" \
		-i "$input_file" \
		-o "$output_file"; then

		echo "[INFO] Conversion successful, moving to finished directory"
		mv "$output_file" "$final_file"
		rm -f "$input_file"

		# Carry the original's location over to the converted file's name.
		if [[ -f "$ORIGINS_DIR/$filename" ]]; then
			mv "$ORIGINS_DIR/$filename" "$ORIGINS_DIR/$(basename "$final_file")"
		fi

		# Mark as completed - only this file's ID, never a shared one.
		if [[ -n $VIDEO_ID ]]; then
			echo "$VIDEO_ID" >>"$COMPLETED_IDS"
			echo "[INFO] Marked video ID $VIDEO_ID as completed"
		fi

		cleanup_file "$filename"
		if [[ $LEGACY_FALLBACK -eq 1 ]]; then
			rm -f "$CURRENT_VIDEO_ID"
		fi
	else
		echo "[ERROR] Conversion failed for $filename"
		rm -f "$output_file" "$input_file"
		if [[ -n $VIDEO_ID ]]; then
			echo "$VIDEO_ID" >>"$FAILED_IDS"
			echo "[INFO] Marked video ID $VIDEO_ID as failed"
		fi
		cleanup_file "$filename"
		if [[ $LEGACY_FALLBACK -eq 1 ]]; then
			rm -f "$CURRENT_VIDEO_ID"
		fi
	fi
done

echo "[INFO] All conversions complete"
