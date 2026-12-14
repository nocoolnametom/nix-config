###############################################################################
#
#  Daily timeline - local collectors for "what did I actually do today"
#
#  Two small collectors write plain files into one folder (`dir`). The
#  morning brief reads that folder next to the cloud sources (Zoom, Slack,
#  Jira, GitLab, Calendar) to rebuild the day.
#
#    1. Claude Code hook (`daily-timeline-claude-hook`)
#       Claude Code runs it on SessionStart, UserPromptSubmit, Stop and
#       SessionEnd. It appends one JSON line per event to
#         <dir>/claude/YYYY-MM-DD.jsonl
#       with the time, session id, repo, branch and the first `promptChars`
#       characters of the prompt. That gives "started on X at 10:02, moved
#       to Y at 10:40" without copying whole transcripts.
#
#       Reading the file:
#         UserPromptSubmit -> Stop   how long Claude worked on that prompt
#         last line of a session is Stop, with no prompt after it
#                                    Claude finished and is waiting: an open
#                                    thread, however long the tab stays open
#       An idle session writes nothing. SessionEnd only fires when a session
#       is closed cleanly, so never rely on it to end a block of work; use a
#       stretch of silence instead.
#
#    2. WakaTime fetch (`daily-timeline-wakatime`, launchd agent)
#       Every `wakatime.refreshMinutes` it asks WakaTime for today and
#       yesterday and writes
#         <dir>/wakatime/YYYY-MM-DD.durations.json   (as WakaTime returns it)
#         <dir>/wakatime/YYYY-MM-DD.spans.json       (heartbeats folded into
#                                                     spans, one track per
#                                                     activity)
#         <dir>/wakatime/YYYY-MM-DD.heartbeats.json  (as WakaTime returns it,
#                                                     kept `keepRawDays` days)
#       Run `daily-timeline-wakatime 2026-12-10` by hand to (re)fetch a day.
#
#       Reading the spans:
#         WakaTime records more than the editor: Slack, Zoom, terminals and
#         Claude sessions arrive as heartbeats whose `entity` is a window
#         title. It stamps those with whatever project and branch it saw
#         last, so on them project and branch mean nothing. The spans
#         therefore run in parallel tracks:
#           file heartbeats    one track per activity + project + branch
#           everything else    one track per activity (meeting,
#                              communicating, ...), no project or branch
#         Tracks overlap on purpose (a meeting and a commit at the same
#         time are two spans). Within a track, `gapMinutes` of silence ends
#         a span; switching windows does not. `what` lists the files or
#         window titles seen, most frequent first.
#
#       Reading the durations: an "Unknown Project" item that starts at
#       midnight and runs for hours is a session left open, not work.
#
#  What the hook leaves out
#
#  Only sessions whose working directory is under one of `roots` are logged.
#  That keeps unattended `claude -p` jobs (slack-triage runs in its state
#  directory) and anything outside the project folders out of the file.
#  Subagent turns are skipped, and so is the SessionStart that follows a
#  compaction (Claude Code tidying its context, not the owner coming back).
#  Set DAILY_TIMELINE_SKIP=1 in the environment
#  of any other job that should never be logged. `promptChars = 0` logs the
#  time, repo and branch but no prompt text.
#
#  The hook prints nothing and always exits 0: Claude Code adds a
#  UserPromptSubmit hook's stdout to the prompt as context, and exit status 2
#  blocks the prompt. A logging hook must do neither.
#
#  Registering the hook
#
#  With `registerClaudeHook` (the default) the hook is shipped as a small
#  Claude Code plugin through programs.claude-code.plugins. Home Manager
#  links it into ~/.claude/skills/daily-timeline, where Claude Code 2.1.157
#  or later loads it as a personal plugin, and its hooks run next to the ones
#  in ~/.claude/settings.json. That file is not touched, so it stays a
#  normal file that Claude Code, `/config` and other tools can keep editing.
#
#  To register it by hand instead, turn the option off and add this to
#  ~/.claude/settings.json:
#
#    "hooks": {
#      "SessionStart":     [ { "hooks": [ { "type": "command", "command": "daily-timeline-claude-hook", "async": true, "timeout": 10 } ] } ],
#      "UserPromptSubmit": [ { "hooks": [ { "type": "command", "command": "daily-timeline-claude-hook", "async": true, "timeout": 10 } ] } ],
#      "Stop":             [ { "hooks": [ { "type": "command", "command": "daily-timeline-claude-hook", "async": true, "timeout": 10 } ] } ],
#      "SessionEnd":       [ { "hooks": [ { "type": "command", "command": "daily-timeline-claude-hook", "timeout": 10 } ] } ]
#    }
#
#  Credentials:
#    wakatime.tokenFile a personal WakaTime OAuth token (sops: wakatime-token),
#                       created at wakatime.com/oauth. This is not the API key
#                       the editor plugins use: WakaTime only accepts that key
#                       for sending activity and answers a read with 403
#                       "API Keys are only for plugins". The token is read at
#                       run time; it is never written to the output folder
#                       and never appears in a process's arguments.
#
#  Behind a TLS-inspecting proxy, give the agent the CA bundle through
#  `environment` (SSL_CERT_FILE and CURL_CA_BUNDLE); launchd does not pass on
#  the shell's.
#
###############################################################################
{
  lib,
  config,
  pkgs,
  ...
}:
let
  cfg = config.services.daily-timeline;
  logFile = "${config.home.homeDirectory}/Library/Logs/daily-timeline.log";
  jsonFormat = pkgs.formats.json { };

  # No `set -e` on purpose (so not writeShellApplication): nothing in here
  # may turn into a failed hook.
  claudeHook = pkgs.writeShellScriptBin "daily-timeline-claude-hook" ''
    {
      PATH=${
        lib.makeBinPath [
          pkgs.jq
          pkgs.git
          pkgs.coreutils
        ]
      }
      [ -n "''${DAILY_TIMELINE_SKIP:-}" ] && exit 0
      dir=''${DAILY_TIMELINE_DIR:-${lib.escapeShellArg cfg.dir}}
      roots=''${DAILY_TIMELINE_ROOTS:-${lib.escapeShellArg (lib.concatStringsSep ":" cfg.roots)}}
      chars=''${DAILY_TIMELINE_PROMPT_CHARS:-${toString cfg.promptChars}}

      input=$(cat)
      cwd=$(jq -r '.cwd // empty' <<<"$input")
      [ -n "$cwd" ] || exit 0
      # Subagent turns are noise; the parent prompt is already logged.
      [ -z "$(jq -r '.agent_id // empty' <<<"$input")" ] || exit 0
      # A compaction restarts the session without the owner doing anything.
      [ "$(jq -r '"\(.hook_event_name):\(.source // "")"' <<<"$input")" != "SessionStart:compact" ] || exit 0

      inside=
      IFS=: read -ra rootList <<<"$roots"
      for root in "''${rootList[@]}"; do
        case "$cwd/" in "$root"/*) inside=1 ;; esac
      done
      [ -n "$inside" ] || exit 0

      repo=$(git -C "$cwd" rev-parse --show-toplevel 2>/dev/null || printf '%s' "$cwd")
      branch=$(git -C "$cwd" rev-parse --abbrev-ref HEAD 2>/dev/null || true)
      mkdir -p "$dir/claude"
      jq -c \
        --arg ts "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
        --arg repo "$repo" --arg branch "$branch" \
        --argjson n "$chars" '
          {
            ts: $ts,
            event: .hook_event_name,
            session: .session_id,
            repo: $repo,
            branch: (if $branch == "" then null else $branch end),
            source: .source,
            reason: .reason,
            prompt: (if (.prompt | type) == "string" and $n > 0
                     then (.prompt | gsub("\\s+"; " ") | .[0:$n]) else null end)
          } | with_entries(select(.value != null))' <<<"$input" \
        >>"$dir/claude/$(date +%Y-%m-%d).jsonl"
    } >/dev/null 2>&1
    exit 0
  '';

  # Heartbeats -> spans, in parallel tracks (see "Reading the spans" above).
  # Only heartbeats on files keep their project and branch. Within a track a
  # new span starts after $gap seconds of silence.
  spansFilter = pkgs.writeText "daily-timeline-spans.jq" ''
    def isfile: (.type == "file") or (.type == null and ((.entity // "") | startswith("/")));
    [.data[] | select(.time != null)
      | (isfile) as $f
      | {time, entity, file: $f,
         key: (if $f then [(.category // "coding"), .project, .branch]
               else [(.category // "unknown"), null, null] end)}]
    | group_by(.key)
    | map(sort_by(.time)
        | reduce .[] as $h ([];
            if length > 0 and ($h.time - .[-1].end) <= $gap
            then .[-1].end = $h.time | .[-1].seen += [$h]
            else . + [{key: $h.key, start: $h.time, end: $h.time, seen: [$h]}]
            end))
    | (add // [])
    | sort_by(.start)
    | map({
        start: (.start | floor | todate), end: (.end | floor | todate),
        minutes: (((.end - .start) / 60) | round),
        activity: .key[0], project: .key[1], branch: .key[2],
        heartbeats: (.seen | length),
        what: (.seen | map(select(.entity != null)
                           | if .file then (.entity | split("/") | .[-1]) else .entity end)
               | group_by(.) | sort_by(-length) | map(.[0]) | .[0:8])
      } | with_entries(select(.value != null)))
  '';

  wakatimeFetch = pkgs.writeShellApplication {
    name = "daily-timeline-wakatime";
    runtimeInputs = [
      pkgs.curl
      pkgs.jq
      pkgs.coreutils
      pkgs.findutils
    ];
    text = ''
      api=${lib.escapeShellArg cfg.wakatime.apiUrl}
      out=${lib.escapeShellArg cfg.dir}/wakatime
      token_file=${lib.escapeShellArg cfg.wakatime.tokenFile}
      gap=${toString (cfg.wakatime.gapMinutes * 60)}
      keep_raw_days=${toString cfg.wakatime.keepRawDays}

      # At login and after a rebuild this agent starts together with the one
      # that decrypts the secrets, so give the token a moment to appear.
      for ((i = 0; i < 30; i++)); do
        [ -r "$token_file" ] && break
        sleep 2
      done
      if [ ! -r "$token_file" ]; then
        echo "$(date '+%F %T') wakatime: cannot read the token file $token_file" >&2
        exit 1
      fi
      token=$(tr -d '[:space:]' <"$token_file")
      mkdir -p "$out"
      tmp=$(mktemp -d)
      trap 'rm -rf "$tmp"' EXIT

      # The header goes to curl on a file descriptor, not on its command line.
      get() {
        curl -fsS --max-time 60 \
          -K <(printf 'header = "Authorization: Bearer %s"\n' "$token") \
          "$api/users/current/$1"
      }

      if [ "$#" -eq 0 ]; then
        set -- "$(date +%F)" "$(date -d yesterday +%F)"
      fi

      failed=0
      for day in "$@"; do
        if get "durations?date=$day" >"$tmp/durations" && jq -e .data "$tmp/durations" >/dev/null; then
          mv "$tmp/durations" "$out/$day.durations.json"
        else
          echo "$(date '+%F %T') wakatime: durations for $day failed" >&2
          failed=1
        fi
        if get "heartbeats?date=$day" >"$tmp/heartbeats" &&
          jq --argjson gap "$gap" -f ${spansFilter} "$tmp/heartbeats" >"$tmp/spans"; then
          mv "$tmp/spans" "$out/$day.spans.json"
          if [ "$keep_raw_days" -gt 0 ]; then
            mv "$tmp/heartbeats" "$out/$day.heartbeats.json"
          fi
        else
          echo "$(date '+%F %T') wakatime: heartbeats for $day failed" >&2
          failed=1
        fi
      done

      # Raw heartbeats are only for checking the spans; drop the old ones.
      find "$out" -name '*.heartbeats.json' -mtime "+$keep_raw_days" -delete
      exit "$failed"
    '';
  };

  hookEntry = async: {
    hooks = [
      (
        {
          type = "command";
          command = lib.getExe claudeHook;
          timeout = 10;
        }
        // lib.optionalAttrs async { async = true; }
      )
    ];
  };

  # The hook as a Claude Code plugin: a manifest and hooks/hooks.json.
  claudePlugin = pkgs.runCommand "daily-timeline-claude-plugin" { } ''
    install -Dm444 ${
      jsonFormat.generate "plugin.json" {
        name = "daily-timeline";
        description = "Logs session and prompt times for the daily work timeline.";
      }
    } $out/.claude-plugin/plugin.json
    install -Dm444 ${
      jsonFormat.generate "hooks.json" {
        hooks = {
          SessionStart = [ (hookEntry true) ];
          UserPromptSubmit = [ (hookEntry true) ];
          Stop = [ (hookEntry true) ];
          # Not async: the session is ending, so a background hook may not finish.
          SessionEnd = [ (hookEntry false) ];
        };
      }
    } $out/hooks/hooks.json
  '';
in
{
  options.services.daily-timeline = {
    enable = lib.mkEnableOption "local collectors (Claude Code hook, WakaTime launchd agent) for the daily work timeline";

    dir = lib.mkOption {
      type = lib.types.str;
      default = "${config.xdg.dataHome}/daily-timeline";
      defaultText = lib.literalExpression ''"''${config.xdg.dataHome}/daily-timeline"'';
      description = ''
        Folder the collectors write to. It has to be somewhere the morning
        brief can read: a folder connected to Claude on this machine, or a
        folder synced to Google Drive if the brief should work while this
        machine is asleep.
      '';
    };

    roots = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ "${config.home.homeDirectory}/Projects" ];
      defaultText = lib.literalExpression ''[ "''${config.home.homeDirectory}/Projects" ]'';
      description = "Only Claude Code sessions started under one of these folders are logged.";
    };

    promptChars = lib.mkOption {
      type = lib.types.ints.unsigned;
      default = 100;
      description = "How much of each prompt to keep, as a topic hint. 0 keeps none.";
    };

    registerClaudeHook = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Register the hook as a Claude Code plugin (programs.claude-code.plugins),
        which leaves ~/.claude/settings.json alone. Turn it off to register the
        hook by hand; see the header for the lines to add.
      '';
    };

    wakatime = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Fetch WakaTime durations and heartbeats on a timer.";
      };
      tokenFile = lib.mkOption {
        type = lib.types.str;
        description = ''
          File holding a personal WakaTime OAuth token, sent as a Bearer
          token. The plugins' API key does not work here: WakaTime refuses
          it for reading.
        '';
      };
      apiUrl = lib.mkOption {
        type = lib.types.str;
        default = "https://wakatime.com/api/v1";
        description = "API base, for a self-hosted Wakapi instead of wakatime.com.";
      };
      refreshMinutes = lib.mkOption {
        type = lib.types.ints.positive;
        default = 30;
        description = "How often to fetch today and yesterday.";
      };
      gapMinutes = lib.mkOption {
        type = lib.types.ints.positive;
        default = 15;
        description = "Silence longer than this ends a span of work.";
      };
      keepRawDays = lib.mkOption {
        type = lib.types.ints.unsigned;
        default = 7;
        description = ''
          Days to keep each day's raw heartbeats next to the spans, to check
          the spans against. They hold every window title WakaTime saw. 0
          keeps none.
        '';
      };
    };

    environment = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      example = {
        SSL_CERT_FILE = "/etc/ssl/certs/ca-certificates.crt";
        CURL_CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt";
      };
      description = "Extra environment variables for the launchd agent.";
    };
  };

  config = lib.mkIf cfg.enable {
    home.packages = [ claudeHook ] ++ lib.optional cfg.wakatime.enable wakatimeFetch;

    programs.claude-code.plugins = lib.mkIf cfg.registerClaudeHook {
      daily-timeline = claudePlugin;
    };

    launchd.agents.daily-timeline-wakatime = lib.mkIf cfg.wakatime.enable {
      enable = true;
      config = {
        ProgramArguments = [ (lib.getExe wakatimeFetch) ];
        EnvironmentVariables = cfg.environment;
        StartInterval = cfg.wakatime.refreshMinutes * 60;
        RunAtLoad = true;
        StandardOutPath = logFile;
        StandardErrorPath = logFile;
      };
    };
  };
}
