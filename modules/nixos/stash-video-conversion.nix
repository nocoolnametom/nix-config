{
  config,
  lib,
  pkgs,
  ...
}:

with lib;
with lib.attrsets;
with lib.lists;
with lib.options;
with lib.types;

let
  cfg = config.services.stash-video-conversion;

  # One file per converted video awaiting upload, named after the local file
  # and holding the original's path on the remote host.
  originsDir = "${cfg.stateDirectory}/origins";

  # While this file exists the launcher does nothing, so the pipeline stays
  # stopped across rebuilds and reboots.
  pauseFlag = "${cfg.stateDirectory}/paused";

  pauseCommand = pkgs.writeShellScriptBin "stash-video-pause" ''
    set -euo pipefail
    if [[ $EUID -ne 0 ]]; then exec sudo "$0" "$@"; fi
    touch "${pauseFlag}"
    # Stops the retry timer and any running stage (an interrupted encode
    # restarts from its incoming file on resume).
    ${pkgs.systemd}/bin/systemctl stop stash-video-conversion.target
    echo "Stash video conversion paused; it stays off until stash-video-resume."
  '';

  resumeCommand = pkgs.writeShellScriptBin "stash-video-resume" ''
    set -euo pipefail
    if [[ $EUID -ne 0 ]]; then exec sudo "$0" "$@"; fi
    rm -f "${pauseFlag}"
    ${pkgs.systemd}/bin/systemctl start stash-video-conversion.target
    echo "Stash video conversion resumed."
  '';

  # Fetch script: Query GraphQL, download first unconverted video
  fetchScript = pkgs.writeShellScript "stash-video-fetch.sh" ''
        set -euo pipefail

        STATE_DIR="${cfg.stateDirectory}"
        COMPLETED_IDS="$STATE_DIR/completed.ids"
        FAILED_IDS="$STATE_DIR/failed.ids"
        CURRENT_QUERY="$STATE_DIR/current-query"
        CURRENT_PAGE="$STATE_DIR/current-page"
        INCOMING_DIR="${cfg.incomingDir}"

        # Initialize state files
        mkdir -p "$STATE_DIR" "$INCOMING_DIR"
        touch "$COMPLETED_IDS" "$FAILED_IDS"

        # Read or initialize query state
        # An emptied or garbled state file counts as missing (start over), so
        # truncating the files resets the cycle just like deleting them.
        QUERY_TYPE=$(cat "$CURRENT_QUERY" 2>/dev/null || true)
        PAGE=$(cat "$CURRENT_PAGE" 2>/dev/null || true)
        if [[ "$QUERY_TYPE" != "high-res" && "$QUERY_TYPE" != "low-res" ]] || [[ ! "$PAGE" =~ ^[1-9][0-9]*$ ]]; then
          QUERY_TYPE="high-res"
          PAGE=1
          echo "$QUERY_TYPE" > "$CURRENT_QUERY"
          echo "$PAGE" > "$CURRENT_PAGE"
        fi

        echo "[INFO] Fetching videos - Query: $QUERY_TYPE, Page: $PAGE"

        # Build GraphQL query based on type using temp file
        QUERY_FILE=$(${pkgs.coreutils}/bin/mktemp)
        trap "rm -f $QUERY_FILE" EXIT

        if [[ "$QUERY_TYPE" == "high-res" ]]; then
          ${pkgs.coreutils}/bin/cat > "$QUERY_FILE" <<'QUERY_END'
    {"operationName":"FindScenes","variables":{"filter":{"q":"","page":PAGE_PLACEHOLDER,"per_page":LIMIT_PLACEHOLDER,"sort":"filesize","direction":"DESC"},"scene_filter":{"video_codec":{"value":"av1","modifier":"NOT_EQUALS"},"resolution":{"value":"FULL_HD","modifier":"GREATER_THAN"},"framerate":{"modifier":"LESS_THAN","value":50}}},"query":"query FindScenes($filter: FindFilterType, $scene_filter: SceneFilterType, $scene_ids: [Int!]){findScenes(filter:$filter,scene_filter:$scene_filter,scene_ids:$scene_ids){scenes{id files{path}}}}"}
    QUERY_END
        else
          ${pkgs.coreutils}/bin/cat > "$QUERY_FILE" <<'QUERY_END'
    {"operationName":"FindScenes","variables":{"filter":{"q":"","page":PAGE_PLACEHOLDER,"per_page":LIMIT_PLACEHOLDER,"sort":"filesize","direction":"DESC"},"scene_filter":{"video_codec":{"value":"av1","modifier":"NOT_EQUALS"},"resolution":{"value":"QUAD_HD","modifier":"LESS_THAN"}}},"query":"query FindScenes($filter: FindFilterType, $scene_filter: SceneFilterType, $scene_ids: [Int!]){findScenes(filter:$filter,scene_filter:$scene_filter,scene_ids:$scene_ids){scenes{id files{path}}}}"}
    QUERY_END
        fi

        # Replace placeholders
        ${pkgs.gnused}/bin/sed -i "s/PAGE_PLACEHOLDER/$PAGE/g" "$QUERY_FILE"
        ${pkgs.gnused}/bin/sed -i "s/LIMIT_PLACEHOLDER/${toString cfg.perPageLimit}/g" "$QUERY_FILE"

        # Make GraphQL request
        RESPONSE=$(${pkgs.curl}/bin/curl -s -X POST "${cfg.graphqlEndpoint}" \
          -H "Content-Type: application/json" \
          -H "ApiKey: $API_KEY" \
          -d @"$QUERY_FILE")

        echo "[DEBUG] GraphQL Response: $RESPONSE"

        # Only a real findScenes answer may drive the page/query state below.
        # Anything else (stash stopped, a placeholder page on its port, an auth
        # or GraphQL error) would otherwise read as "no scenes" and advance or
        # reset the state as if the library were exhausted.
        if ! echo "$RESPONSE" | ${pkgs.jq}/bin/jq -e '.data.findScenes.scenes | type == "array"' >/dev/null 2>&1; then
          echo "[ERROR] Stash did not return scene results (is it running and reachable?); leaving state untouched" >&2
          exit 1
        fi

        # Parse response and extract scenes
        SCENES=$(echo "$RESPONSE" | ${pkgs.jq}/bin/jq -r '.data.findScenes.scenes // []')
        SCENE_COUNT=$(echo "$SCENES" | ${pkgs.jq}/bin/jq 'length')

        echo "[INFO] Found $SCENE_COUNT scenes in response"

        # If no scenes, try next page or switch query
        if [[ "$SCENE_COUNT" -eq 0 ]]; then
          if [[ "$QUERY_TYPE" == "high-res" ]]; then
            echo "[INFO] High-res query exhausted, switching to low-res"
            echo "low-res" > "$CURRENT_QUERY"
            echo "1" > "$CURRENT_PAGE"
            # Recursively call ourselves to try the next query
            exec "$0"
          else
            echo "[INFO] All queries exhausted, no more videos to convert"
            exit 0
          fi
        fi

        # Find first unconverted video
        FOUND_VIDEO=""
        for i in $(seq 0 $((SCENE_COUNT - 1))); do
          VIDEO_ID=$(echo "$SCENES" | ${pkgs.jq}/bin/jq -r ".[$i].id")
          VIDEO_PATH=$(echo "$SCENES" | ${pkgs.jq}/bin/jq -r ".[$i].files[0].path")

          # Check if already processed
          if grep -Fxq "$VIDEO_ID" "$COMPLETED_IDS" || grep -Fxq "$VIDEO_ID" "$FAILED_IDS"; then
            echo "[INFO] Skipping already processed video ID: $VIDEO_ID"
            continue
          fi

          FOUND_VIDEO="$VIDEO_ID:$VIDEO_PATH"
          break
        done

        # If no unconverted video found on this page, try next page
        if [[ -z "$FOUND_VIDEO" ]]; then
          NEXT_PAGE=$((PAGE + 1))
          echo "[INFO] No unconverted videos on page $PAGE, trying page $NEXT_PAGE"
          echo "$NEXT_PAGE" > "$CURRENT_PAGE"
          # Recursively call ourselves to try the next page
          exec "$0"
        fi

        # Parse found video
        VIDEO_ID=$(echo "$FOUND_VIDEO" | cut -d: -f1)
        VIDEO_PATH=$(echo "$FOUND_VIDEO" | cut -d: -f2-)

        # Normalize path: if it doesn't start with /, prepend it
        if [[ "$VIDEO_PATH" != /* ]]; then
          VIDEO_PATH="/$VIDEO_PATH"
        fi

        echo "[INFO] Downloading video ID $VIDEO_ID from $VIDEO_PATH"

        # Per-file ID sidecar, written BEFORE the download starts. Without it
        # an interrupted fetch leaves the file without any recorded ID, so the
        # convert service can never complete it and it gets fetched again. An
        # orphan sidecar with no file is harmless (convert prunes it).
        # Both the ID (line 1) and the original's remote path (line 2) live in
        # the sidecar, so save both here, before rsync publishes the input.
        SIDECAR_DIR="$STATE_DIR/incoming-ids"
        LOCAL_NAME=$(basename "$VIDEO_PATH")
        if [[ -e "$INCOMING_DIR/$LOCAL_NAME" ]]; then
          # The basename is occupied: a restart fetching a new scene with the
          # same name would assign the new scene's ID to the old file, so stop
          # and let the convert service handle the existing input first.
          echo "[INFO] $LOCAL_NAME is still in $INCOMING_DIR; leaving it to convert"
          exit 0
        fi
        mkdir -p "$SIDECAR_DIR"
        printf '%s\n%s\n' "$VIDEO_ID" "$VIDEO_PATH" > "$SIDECAR_DIR/$LOCAL_NAME"

        # Rsync the video file
        ${pkgs.rsync}/bin/rsync -avz --progress \
          -e "${pkgs.openssh}/bin/ssh -i $SSH_KEY_PATH -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null" \
          "${cfg.remoteUser}@${cfg.remoteHost}:$VIDEO_PATH" \
          "$INCOMING_DIR/"

        echo "[INFO] Download complete"
  '';

  # Convert script: Convert all videos in incoming dir. The logic lives in a
  # standalone file (stash-video-convert.sh, next to this module) so the
  # regression test can run it directly against fixture directories; the unit
  # reads config from the environment set by the systemd service below.
  convertScript = pkgs.writeShellApplication {
    name = "stash-video-convert";
    runtimeInputs = with pkgs; [
      ffmpeg
      handbrake
      coreutils
      gawk
      util-linux # for flock, used when sharedLockPath is set
    ];
    text = builtins.readFile ./stash-video-convert.sh;
  };

  # Upload script: send each converted file back next to its original, as a
  # sibling with the converted suffix (X.mp4 -> X.webm). Library managers that
  # own the original's path see the original untouched; once the original is
  # deleted, the converted file is already in the expected folder. Files with
  # no recorded origin (converted before origins were tracked) go to the
  # remoteUploadDir staging directory as before.
  uploadScript = pkgs.writeShellScript "stash-video-upload.sh" ''
    set -euo pipefail

    STATE_DIR="${cfg.stateDirectory}"
    FINISHED_DIR="${cfg.finishedDir}"
    EMPTY_FLAG="$STATE_DIR/empty-incoming-flag"
    ORIGINS_DIR="${originsDir}/finished"
    REMOTE="${cfg.remoteUser}@${cfg.remoteHost}"
    SSH=(${pkgs.openssh}/bin/ssh -i "$SSH_KEY_PATH" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null)

    # Check for files to upload (both webm and mkv)
    shopt -s nullglob
    FILES=("$FINISHED_DIR"/*.webm "$FINISHED_DIR"/*.mkv)
    shopt -u nullglob

    FAILED=0
    for file in "''${FILES[@]}"; do
      name="$(basename "$file")"
      # Finished files are keyed by scene ID; the intended sibling name is
      # derived from the remote path recorded at conversion time, not from
      # the finished file's name.
      if [[ $name == *.av1.mkv ]]; then
        vid_id=''${name%.av1.mkv}
        output_ext=av1.mkv
      else
        vid_id=''${name%.*}
        output_ext=''${name#*.}
      fi
      record="$ORIGINS_DIR/$vid_id"
      legacy_record=0
      # Pre-upgrade records live at origins/<finished basename> (the parent
      # directory, not origins/finished/); keep them so queued encodes survive
      # the upgrade.
      if [[ ! -f "$record" && -f "${originsDir}/$name" ]]; then
        record="${originsDir}/$name"
        legacy_record=1
      fi
      dest="${cfg.remoteUploadDir}"
      sibling_name=""

      if [[ -f "$record" ]]; then
        origin_path=$(cat "$record")
        origin_dir=$(dirname "$origin_path")
        if [[ $legacy_record -eq 1 ]]; then
          # Pre-upgrade record: its queued filename (e.g. clip.part.webm) is
          # not a scene ID plus extension, so use it unchanged as the
          # sibling name.
          sibling_name="$name"
        else
          # Stem from the basename; when the derived name collides with the
          # original (a source already named clip.webm), disambiguate with
          # .av1 as the old converter did.
          origin_base=$(basename "$origin_path")
          stem=$(basename "''${origin_path%.*}")
          sibling_name="$stem.$output_ext"
          if [[ "$sibling_name" == "$origin_base" ]]; then
            sibling_name="$stem.av1.$output_ext"
          fi
        fi
        # Never overwrite something already at the sibling path; fall back to
        # staging so it can be sorted out by hand.
        set +e
        "''${SSH[@]}" "$REMOTE" "test -e $(printf '%q' "$origin_dir/$sibling_name")"
        exists_rc=$?
        set -e
        if [[ $exists_rc -eq 1 ]]; then
          dest="$origin_dir"
        elif [[ $exists_rc -eq 0 ]]; then
          # The sibling is already on the remote. Only when it contains this
          # exact encode (checksum match) is a previous run's success to
          # treat as complete, so only then may the local copy be removed.
          # Equal size alone is not enough. The remote side always uses bare
          # commands: the remote host is not this machine.
          local_sha=$(sha256sum "$file" | cut -d' ' -f1)
          set +e
          remote_rc=0
          remote_sha=$("''${SSH[@]}" "$REMOTE" "sha256sum $(printf '%q' "$origin_dir/$sibling_name")" 2>/dev/null) || remote_rc=$?
          set -e
          remote_sha=''${remote_sha%% *}
          if [[ $remote_rc -eq 0 && -n "$remote_sha" ]]; then
            if [[ "$remote_sha" == "$local_sha" ]]; then
              echo "[INFO] $origin_dir/$sibling_name already matches (checksum); treating as uploaded"
              # Remove the media before its origin record, so an interrupted
              # cleanup retries against the sibling on the next run.
              rm -f "$file"
              rm -f "$record"
              continue
            fi
            echo "[WARN] $origin_dir/$sibling_name already exists but differs; uploading to staging instead"
            # Staging must not reuse the sibling name: two scenes named
            # clip.mp4 would collide. Keep the scene-ID basename instead.
            sibling_name=""
          else
            echo "[ERROR] Could not checksum $origin_dir/$sibling_name on ${cfg.remoteHost} (ssh exit $remote_rc); leaving $name for the next run"
            FAILED=$((FAILED + 1))
            continue
          fi
        else
          echo "[ERROR] Could not check $origin_dir on ${cfg.remoteHost} (ssh exit $exists_rc); leaving $name for the next run"
          FAILED=$((FAILED + 1))
          continue
        fi
      else
        echo "[INFO] No recorded origin for $name; uploading to staging"
      fi

      echo "[INFO] Uploading $name to $dest/"
      # Don't exit on rsync errors - whether the local file was removed is the
      # real success indicator.
      set +e
      if [[ -n "$sibling_name" ]]; then
        dest_spec="$REMOTE:$dest/$sibling_name"
      else
        dest_spec="$REMOTE:$dest/"
      fi
      ${pkgs.rsync}/bin/rsync -av --progress --remove-source-files \
        --chmod=F664 ${optionalString (cfg.remoteFileGroup != null) "--chown=:${cfg.remoteFileGroup}"} \
        -e "''${SSH[*]}" \
        "$file" \
        "$dest_spec"
      RSYNC_EXIT=$?
      set -e

      if [[ ! -e "$file" ]]; then
        rm -f "$record"
        echo "[INFO] Uploaded $name"
      else
        echo "[ERROR] Upload of $name failed (rsync exit $RSYNC_EXIT); it stays in $FINISHED_DIR"
        FAILED=$((FAILED + 1))
      fi
    done

    if [[ ''${#FILES[@]} -eq 0 ]]; then
      echo "[INFO] No files to upload"
    elif [[ $FAILED -gt 0 ]]; then
      echo "[ERROR] $FAILED of ''${#FILES[@]} uploads failed"
      exit 1
    fi

    # Check if we should stop (empty flag was set by convert service)
    if [[ -f "$EMPTY_FLAG" ]]; then
      echo "[INFO] Nothing left to convert; stopping this conversion cycle"
      # Exit successfully but let ExecStartPost handle not restarting
      exit 0
    fi

    echo "[INFO] Upload complete, will restart fetch service"
  '';

  # Launcher script: (re)start the fetch -> convert -> upload chain at whichever
  # stage has pending work. Runs on activation and from a timer, so a cycle that
  # died (stash unreachable, a failed upload) resumes on its own. Does nothing
  # while any stage is already running.
  launcherScript = pkgs.writeShellScript "stash-video-launcher.sh" ''
    set -euo pipefail
    systemctl=${pkgs.systemd}/bin/systemctl

    # Set by stash-video-pause; survives rebuilds and reboots, which would
    # otherwise start the target (and so this launcher) again.
    if [[ -e "${pauseFlag}" ]]; then
      echo "[INFO] Paused (${pauseFlag} exists); run stash-video-resume to continue"
      exit 0
    fi

    for unit in stash-video-fetch stash-video-convert stash-video-upload; do
      state="$($systemctl show -p ActiveState --value "$unit.service")"
      case "$state" in
        active | activating | deactivating | reloading)
          echo "[INFO] $unit is $state; leaving the running cycle alone"
          exit 0
          ;;
      esac
    done

    shopt -s nullglob
    finished=("${cfg.finishedDir}"/*.webm "${cfg.finishedDir}"/*.mkv)
    incoming=("${cfg.incomingDir}"/*)
    pending=("${cfg.stateDirectory}/pending"/*)
    shopt -u nullglob

    if [[ ''${#pending[@]} -gt 0 ]]; then
      # An interrupted encode must be fully recorded before the upload service
      # consumes its output.
      echo "[INFO] Repairing ''${#pending[@]} pending encode(s); resuming at convert"
      next=stash-video-convert
    elif [[ ''${#finished[@]} -gt 0 ]]; then
      echo "[INFO] Resuming at upload (''${#finished[@]} finished files)"
      next=stash-video-upload
    elif [[ ''${#incoming[@]} -gt 0 ]]; then
      echo "[INFO] Resuming at convert (''${#incoming[@]} incoming files)"
      next=stash-video-convert
    else
      echo "[INFO] Starting a new cycle at fetch"
      # A new cycle: clear the previous cycle's "nothing left" marker so the
      # upload service loops back into fetch again.
      rm -f "${cfg.stateDirectory}/empty-incoming-flag"
      next=stash-video-fetch
    fi

    # A unit that hit its start limit stays refused until reset.
    $systemctl reset-failed "$next.service" 2>/dev/null || true
    $systemctl start --no-block "$next.service"
  '';

in
{
  options.services.stash-video-conversion = {
    enable = mkEnableOption "Remote video conversion from bert";

    environmentFile = mkOption {
      type = nullOr str;
      default = null;
      description = ''
        Path to environment file containing secrets. Should define:
        - API_KEY: API key for GraphQL authentication
        - SSH_KEY_PATH: Path to SSH private key for rsync authentication

        Example using sops-nix:
        ```nix
        sops.secrets."bert-stashapp-api-key" = { };
        sops.secrets."stash-video-rsync-key" = {
          mode = "0600";
        };
        sops.templates."stash-video-conversion.env".content = '''
          API_KEY=''${config.sops.placeholder."bert-stashapp-api-key"}
          SSH_KEY_PATH=''${config.sops.secrets."stash-video-rsync-key".path}
        ''';
        services.stash-video-conversion.environmentFile =
          config.sops.templates."stash-video-conversion.env".path;
        ```
      '';
    };

    graphqlEndpoint = mkOption {
      type = str;
      description = "Full GraphQL endpoint URL (e.g., http://192.168.1.10:9999/graphql)";
      example = "http://192.168.1.10:9999/graphql";
    };

    remoteHost = mkOption {
      type = str;
      description = "Remote hostname or IP for rsync operations";
      example = "192.168.1.10";
    };

    remoteUser = mkOption {
      type = str;
      description = "Username for remote rsync operations";
    };

    remoteUploadDir = mkOption {
      type = str;
      description = ''
        Remote staging directory for converted files whose original location
        is unknown or already taken. Normally a converted file is uploaded
        next to its original instead.
      '';
      example = "/arkenstone/stash/library/unorganized/_staging/finished";
    };

    remoteFileGroup = mkOption {
      type = nullOr str;
      default = null;
      example = "media";
      description = ''
        Group to give uploaded files on the remote host (the remote user must
        be a member). Null keeps the remote user's default group.
      '';
    };

    launcherInterval = mkOption {
      type = nullOr str;
      default = "*:0/30";
      description = ''
        systemd OnCalendar expression for re-running the launcher, which
        resumes a cycle that stopped (for example while stash was unreachable)
        or starts a new one. Null disables the timer, leaving only activation
        to start cycles.
      '';
    };

    incomingDir = mkOption {
      type = str;
      description = "Local directory for downloaded videos to be converted";
    };

    transcodingDir = mkOption {
      type = str;
      description = "Local directory for videos currently being transcoded";
    };

    finishedDir = mkOption {
      type = str;
      description = "Local directory for successfully converted videos";
    };

    handbrakePresetJsonFilePath = mkOption {
      type = str;
      description = "Path to Handbrake preset export file";
    };

    handbrakePreset = mkOption {
      type = str;
      description = "Name of Handbrake preset to use";
    };

    stateDirectory = mkOption {
      type = str;
      default = "/var/lib/stash-video-conversion";
      description = "Directory for storing state files (completed/failed IDs)";
    };

    perPageLimit = mkOption {
      type = int;
      default = 50;
      description = "Number of videos to request per GraphQL query page";
    };

    memoryHigh = mkOption {
      type = nullOr str;
      default = null;
      description = ''
        MemoryHigh for the convert service (one-shot; encode-heavy only).
        The kernel starts reclaiming memory aggressively past this point.
        Null keeps the unit unlimited (the pre-2026-12-18 behaviour).
      '';
    };

    memoryMax = mkOption {
      type = nullOr str;
      default = null;
      description = ''
        MemoryMax for the convert service (one-shot). Excess memory kills
        the unit; the launcher timer resumes the cycle later. Null keeps the
        unit unlimited (the pre-2026-12-18 behaviour).
      '';
    };

    sharedLockPath = mkOption {
      type = nullOr str;
      default = null;
      description = ''
        Path to a shared flock file, created on boot with mode 0666. At most
        one transcode across all pipelines using this path runs at a time;
        a cycle found while the lock is held aborts and resumes on the retry
        timer. Null disables the shared lock.
      '';
    };

    maxInterruptions = mkOption {
      type = ints.positive;
      default = 20;
      description = ''
        How many times an encode of one video may be cut short by something
        outside the file (the OOM killer, or a full disk) before the file is
        moved aside. These do not count as failed attempts.
      '';
    };

    minAvailableMemoryGB = mkOption {
      type = nullOr ints.positive;
      default = null;
      description = ''
        Do not start an encode while the host's available memory
        (MemAvailable) is below this many GiB; the cycle ends and the
        launcher timer resumes it later. Null disables the check.
      '';
    };

    minFreeDiskGB = mkOption {
      type = nullOr ints.positive;
      default = null;
      description = ''
        Do not start an encode unless the transcoding directory's filesystem
        has room for the input's size plus this many GiB; the cycle ends and
        the launcher timer resumes it later. Null disables the check.
      '';
    };

    user = mkOption {
      type = str;
      default = "stash-video-conversion";
      description = "User account for running the conversion services";
    };

    group = mkOption {
      type = str;
      default = "stash-video-conversion";
      description = "Group for the conversion services user";
    };
  };

  config = mkIf cfg.enable {
    environment.systemPackages = [
      pauseCommand
      resumeCommand
    ];

    # Create user and group
    users.users.${cfg.user} = {
      isSystemUser = true;
      group = cfg.group;
      description = "Bert video conversion service user";
    };

    users.groups.${cfg.group} = { };

    # Create directories with proper ownership via tmpfiles
    systemd.tmpfiles.rules = [
      "d ${cfg.stateDirectory} 0755 ${cfg.user} ${cfg.group} -"
      "d ${cfg.incomingDir} 0755 ${cfg.user} ${cfg.group} -"
      "d ${cfg.transcodingDir} 0755 ${cfg.user} ${cfg.group} -"
      "d ${cfg.finishedDir} 0755 ${cfg.user} ${cfg.group} -"
      "d ${originsDir} 0755 ${cfg.user} ${cfg.group} -"
      "d ${cfg.stateDirectory}/incoming-ids 0755 ${cfg.user} ${cfg.group} -"
      "d ${cfg.stateDirectory}/quarantine 0755 ${cfg.user} ${cfg.group} -"
      "d ${cfg.stateDirectory}/pending 0755 ${cfg.user} ${cfg.group} -"
      "d ${cfg.stateDirectory}/failed 0755 ${cfg.user} ${cfg.group} -"
      "d ${cfg.stateDirectory}/attempts 0755 ${cfg.user} ${cfg.group} -"
      "d ${originsDir}/finished 0755 ${cfg.user} ${cfg.group} -"
    ]
    ++ lib.optional (cfg.sharedLockPath != null) "f ${cfg.sharedLockPath} 0666 - - -";

    # Fetch service: Query GraphQL and download video
    systemd.services.stash-video-fetch = {
      partOf = [ "stash-video-conversion.target" ];
      description = "Stash Video Conversion - Fetch Service";

      # Rate limiting: max 5 restarts in 5 minutes
      startLimitIntervalSec = 300;
      startLimitBurst = 5;

      serviceConfig = {
        Type = "oneshot";
        User = cfg.user;
        Group = cfg.group;
        ExecStart = fetchScript;
        EnvironmentFile = mkIf (cfg.environmentFile != null) cfg.environmentFile;
        # Start convert service after successful completion (+ prefix runs as root)
        ExecStartPost = "+${pkgs.systemd}/bin/systemctl start --no-block stash-video-convert.service";
      };

      # A switch must not kill a running transfer or a long encode midway; the
      # new script takes effect from the next cycle.
      restartIfChanged = false;

      # Don't start on boot
      wantedBy = mkForce [ ];
    };

    # Convert service: Transcode videos
    systemd.services.stash-video-convert = {
      partOf = [ "stash-video-conversion.target" ];
      description = "Stash Video Conversion - Convert Service";

      # Rate limiting: max 5 restarts in 5 minutes
      startLimitIntervalSec = 300;
      startLimitBurst = 5;

      # The environment option, not an Environment list: the latter splits
      # values on spaces and loses the quotes (a preset name like
      # "My AV1 Preset" or a path with spaces would be truncated). It
      # serializes with quoting that systemd can read back.
      environment = {
        STATE_DIR = cfg.stateDirectory;
        INCOMING_DIR = cfg.incomingDir;
        TRANSCODING_DIR = cfg.transcodingDir;
        FINISHED_DIR = cfg.finishedDir;
        ORIGINS_DIR = originsDir;
        PRESET_FILE = cfg.handbrakePresetJsonFilePath;
        PRESET_NAME = cfg.handbrakePreset;
        MAX_INTERRUPTIONS = toString cfg.maxInterruptions;
      }
      // lib.optionalAttrs (cfg.minAvailableMemoryGB != null) {
        MIN_AVAILABLE_MEM_GB = toString cfg.minAvailableMemoryGB;
      }
      // lib.optionalAttrs (cfg.minFreeDiskGB != null) {
        MIN_FREE_DISK_GB = toString cfg.minFreeDiskGB;
      }
      // lib.optionalAttrs (cfg.sharedLockPath != null) {
        SHARED_LOCK_PATH = cfg.sharedLockPath;
      };

      serviceConfig = {
        Type = "oneshot";
        User = cfg.user;
        Group = cfg.group;
        ExecStart = lib.getExe convertScript;
        EnvironmentFile = mkIf (cfg.environmentFile != null) cfg.environmentFile;
        # Sacrificial crasher: the kernel kills this encode-heavy unit rather
        # than ComfyUI/sshd/Stash when memory runs short; the launcher timer
        # resumes later. Null leaves the unit unlimited.
        MemoryMax = cfg.memoryMax;
        MemoryHigh = cfg.memoryHigh;
        # Start upload service after successful completion (+ prefix runs as root)
        ExecStartPost = "+${pkgs.systemd}/bin/systemctl start --no-block stash-video-upload.service";
      };

      # A switch must not kill a running transfer or a long encode midway; the
      # new script takes effect from the next cycle.
      restartIfChanged = false;

      # Don't start on boot
      wantedBy = mkForce [ ];
    };

    # Upload service: Rsync back to bert
    systemd.services.stash-video-upload = {
      partOf = [ "stash-video-conversion.target" ];
      description = "Stash Video Conversion - Upload Service";

      # Rate limiting: max 5 restarts in 5 minutes
      startLimitIntervalSec = 300;
      startLimitBurst = 5;

      serviceConfig = {
        Type = "oneshot";
        User = cfg.user;
        Group = cfg.group;
        ExecStart = uploadScript;
        EnvironmentFile = mkIf (cfg.environmentFile != null) cfg.environmentFile;
        # Loop back to fetch service only if upload was successful (no empty flag)
        # + prefix runs as root so systemctl has permission
        ExecStartPost =
          "+"
          + pkgs.writeShellScript "upload-post.sh" ''
            if [[ -f "${cfg.stateDirectory}/empty-incoming-flag" ]]; then
              echo "[INFO] Empty flag detected, not restarting fetch service"
              exit 0
            fi
            ${pkgs.systemd}/bin/systemctl start --no-block stash-video-fetch.service
          '';
      };

      # A switch must not kill a running transfer or a long encode midway; the
      # new script takes effect from the next cycle.
      restartIfChanged = false;

      # Don't start on boot
      wantedBy = mkForce [ ];
    };

    # Retry timer: resumes a cycle that died, or starts a new one to pick up
    # newly added scenes.
    systemd.timers.stash-video-launcher = mkIf (cfg.launcherInterval != null) {
      description = "Stash Video Conversion - resume or start a cycle";
      # Hangs off the target (not timers.target) so stopping the target stops
      # the retries too.
      wantedBy = [ "stash-video-conversion.target" ];
      partOf = [ "stash-video-conversion.target" ];
      timerConfig = {
        OnCalendar = cfg.launcherInterval;
        RandomizedDelaySec = "2min";
      };
    };

    # Launcher service: Kicks off the state machine and returns immediately
    systemd.services.stash-video-launcher = {
      partOf = [ "stash-video-conversion.target" ];
      description = "Stash Video Conversion - Launcher";

      serviceConfig = {
        Type = "oneshot";
        ExecStart = launcherScript;
      };

      # Don't start on boot
      wantedBy = mkForce [ ];
    };

    # On/off switch for the whole pipeline. Every stage and the retry timer are
    # PartOf this target:
    #   start   -> arms the timer and runs the launcher (resumes pending work)
    #   stop    -> disarms the timer and stops any running stage
    #   restart -> both; an interrupted encode restarts from its incoming file
    # Started at boot (and again by rebuilds), so a plain stop is temporary.
    # For a pause that sticks, use stash-video-pause / stash-video-resume.
    systemd.targets.stash-video-conversion = {
      description = "Stash Video Conversion Target";
      wantedBy = [ "multi-user.target" ];
      wants = [
        "stash-video-launcher.service"
      ];
    };
  };
}
