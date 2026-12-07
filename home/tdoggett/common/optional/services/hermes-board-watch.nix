###############################################################################
#
#  Board watch: an outside liveness check for the Hermes gateway and the
#  Kanban board, plus a daily backup of the board's database.
#
#  The gateway (hermes-agent.service) restarts itself on crashes
#  (Restart=always), and a card whose model stalls keeps heartbeating (see
#  the stall-watch team skill), so neither failure shows on the board. This
#  module watches from outside, as systemd *user* timers:
#
#    hermes-board-watch   2 min after the timer starts, then every
#      `interval` (default 15min):
#      a. the gateway unit's state (a finding when it is not "active");
#      b. the host-side board checks (stall-watch, board-checks) in the team
#         skills' library.
#         Findings are lines; the first run only writes a baseline
#         (seen.txt) and pages no one, each later run alerts once per new
#         finding key (the line with its elapsed/idle minute counters
#         stripped). If ntfy is configured, new findings go out as one
#         message; they always go to the journal too.
#
#    hermes-board-backup  daily (OnCalendar): a read-only sqlite3 .backup of
#      kanban.db into `backup.dir`, keeping the newest `backup.keep`. The
#      board database is local-only state (the 2026-12-06 wipe nearly lost
#      it; a purge would have been unrecoverable).
#
#  Detection only: blocked/review-requested events and other card transitions
#  are the notifier side (card H1, wave 3) and are not covered here.
#
#  When Hermes runs as the system service (hermes-system.nix), the user
#  timers here are off and that module runs the same two scripts as system
#  units under the service user, against the system gateway and board.
###############################################################################
{
  config,
  lib,
  osConfig ? { },
  pkgs,
  ...
}:
let
  cfg = config.services.hermes-board-watch;
  systemMode = osConfig.services.hermes-system.enable or false;

  # The watch script. A finding is a line; its key (the line with the
  # elapsed/idle minute counters stripped) is what dedupes. seen.txt holds
  # the keys already alerted: absent on the first run, which writes the
  # baseline and alerts nothing (the board already carries old findings
  # that must not page anyone).
  watch = pkgs.writeShellApplication {
    name = "hermes-board-watch";
    runtimeInputs = [
      pkgs.bash
      pkgs.coreutils
      pkgs.curl
      pkgs.gnugrep
      pkgs.gnused
      pkgs.sqlite
      pkgs.systemd
    ];
    text = ''
      state=''${XDG_STATE_HOME:-$HOME/.local/state}/hermes-board-watch
      mkdir -p "$state"
      seen=$state/seen.txt
      out=$(mktemp) err=$(mktemp)
      trap 'rm -f "$out" "$err"' EXIT

      # 1. Findings, one per line: the gateway's state, then each check's
      #    output minus its all-clear lines. A check that can't run is a
      #    finding too (board-checks exits 1 when it finds something, so
      #    only exit codes above 1 count as failures).
      findings=""
      add() { findings+="$1"$'\n'; }
      # --user for the user service, --system when hermes-system runs this.
      gw=$(systemctl "''${HERMES_GATEWAY_SCOPE:---user}" is-active hermes-agent 2>/dev/null || true)
      [ "$gw" = active ] || add "gateway hermes-agent is ''${gw:-unknown}"
      for check in ${lib.escapeShellArgs cfg.checks}; do
        if [ ! -f "$check" ]; then
          add "check missing: $check"
          continue
        fi
        rc=0
        bash "$check" >"$out" 2>"$err" || rc=$?
        if [ "$rc" -gt 1 ]; then
          add "check failed: $check (exit $rc): $(head -c 200 "$err" | tr '\n' ' ')"
          continue
        fi
        while IFS= read -r line; do
          case $line in
            "" | "no running cards" | *"-> OK") ;;
            *) add "$line" ;;
          esac
        done <"$out"
      done

      # 2. Dedupe. A finding's key is its line without the minute counters,
      #    which change on every run.
      keys=$(printf '%s' "$findings" | sed -E 's/ (elapsed|idle)=[0-9]+m//g' | sort -u)

      # The first run (no seen.txt yet, even with nothing found) only writes
      # the baseline: the board already carries old findings that must not
      # page anyone.
      if [ ! -f "$seen" ]; then
        printf '%s\n' "$keys" | grep -v '^$' >"$seen" || true
        echo "hermes-board-watch: baseline of $(grep -c . "$seen" || true) finding(s) written to $seen; nothing sent"
        exit 0
      fi
      new=$(printf '%s\n' "$keys" | grep -v '^$' | grep -vxF -f "$seen" || true)
      [ -n "$new" ] || exit 0

      # 3. New findings: remember them, log them, and send them as one ntfy
      #    message when ntfy is configured.
      printf '%s\n' "$new" >>"$seen"
      echo "hermes-board-watch: $(grep -c . <<<"$new") new finding(s):"
      printf '%s\n' "$new"
      url=${lib.escapeShellArg (toString cfg.ntfy.url)}
      topic=${lib.escapeShellArg (toString cfg.ntfy.topic)}
      if [ -n "$url" ] && [ -n "$topic" ]; then
        auth=()
        [ -n "''${NTFY_TOKEN:-}" ] && auth=(-H "Authorization: Bearer $NTFY_TOKEN")
        if ! curl -fsS --max-time 30 -o /dev/null -H "Title: Hermes board watch" "''${auth[@]}" \
          --data-binary "$(head -c 3500 <<<"$new")" "$url/$topic"; then
          echo "hermes-board-watch: ntfy publish failed; the findings are only in this log" >&2
          exit 1
        fi
      fi
    '';
  };

  # A consistent copy of the board database (sqlite's online backup, safe
  # while the gateway writes to it), then all but the newest `keep` removed.
  backup = pkgs.writeShellApplication {
    name = "hermes-board-backup";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.findutils
      pkgs.sqlite
    ];
    text = ''
      db=''${HERMES_HOME:?}/kanban.db
      # hermes-system points this at the service user's state instead.
      dir=''${HERMES_BOARD_BACKUP_DIR:-${lib.escapeShellArg cfg.backup.dir}}
      [ -f "$db" ] || {
        echo "hermes-board-backup: no board database at $db" >&2
        exit 1
      }
      mkdir -p "$dir"
      target=$dir/kanban-$(date +%F).db
      sqlite3 -readonly "$db" ".backup '$target'"
      # kanban-YYYY-MM-DD.db: name order is date order.
      find "$dir" -maxdepth 1 -name 'kanban-*.db' -printf '%f\n' | sort -r \
        | tail -n +$((${toString cfg.backup.keep} + 1)) | while IFS= read -r old; do
          rm -f -- "$dir/$old"
        done
      echo "hermes-board-backup: wrote $target (keeping ${toString cfg.backup.keep})"
    '';
  };
in
{
  options.services.hermes-board-watch = {
    enable = lib.mkEnableOption "the board watch timer (gateway liveness + board checks) and the kanban.db backup timer";

    interval = lib.mkOption {
      type = lib.types.str;
      default = "15min";
      description = "Time between board watch runs (OnUnitActiveSec).";
    };

    checks = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = lib.map (rel: "${config.services.hermes-build-team.skillsDir}/devops/${rel}/check.sh") [
        "stall-watch"
        "board-checks"
      ];
      defaultText = "map (rel: <hermes-build-team.skillsDir>/devops/\${rel}/check.sh) [ \"stall-watch\" \"board-checks\" ]";
      description = ''
        Host-side check scripts to run, each printing one line per finding.
        A missing script is itself a finding ("check missing: <path>"); the
        exit code is ignored (board-checks exits 1 when it finds something).
      '';
    };

    ntfy = {
      url = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Base URL of the ntfy server (no topic path); null = findings go to the journal only.";
      };
      topic = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "ntfy topic to publish findings to; null = findings go to the journal only.";
      };
      environmentFile = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = lib.literalExpression ''config.sops.templates."hermes-board-watch.env".path'';
        description = "Path to an env file with NTFY_TOKEN; sent as a Bearer token when set.";
      };
    };

    backup = {
      keep = lib.mkOption {
        type = lib.types.ints.positive;
        default = 14;
        description = "How many kanban-*.db backup files to keep.";
      };
      dir = lib.mkOption {
        type = lib.types.str;
        default = "${config.xdg.stateHome}/hermes-board-watch/backups";
        defaultText = lib.literalExpression "\${xdg.stateHome}/hermes-board-watch/backups";
        description = "Directory for the daily kanban.db backups (user service only; the system service keeps them under its state directory).";
      };
    };

    # For hermes-system.nix, which runs these as system units in system mode.
    scripts = lib.mkOption {
      type = lib.types.attrsOf lib.types.package;
      readOnly = true;
      internal = true;
      default = { inherit watch backup; };
      description = "The watch and backup scripts, for hermes-system.nix.";
    };
  };

  config = lib.mkIf (cfg.enable && !systemMode) {
    systemd.user.services.hermes-board-watch = {
      Unit.Description = "Hermes board watch: gateway liveness + board checks, alerting new findings once";
      Service = {
        Type = "oneshot";
        # systemd doesn't expand variables inside Environment=, so both are
        # spelled out (stall-watch reads KANBAN_DB, board-checks HERMES_HOME).
        Environment = [
          "HERMES_HOME=${config.services.hermes-agent.hermesHome}"
          "KANBAN_DB=${config.services.hermes-agent.hermesHome}/kanban.db"
        ];
        EnvironmentFile = lib.optional (cfg.ntfy.environmentFile != null) cfg.ntfy.environmentFile;
        ExecStart = "${watch}/bin/hermes-board-watch";
      };
    };
    systemd.user.timers.hermes-board-watch = {
      Unit.Description = "Run the Hermes board watch";
      # OnActiveSec starts the cycle when the timer itself starts (a switch
      # long after boot would otherwise never fire it: the service has no
      # last activation for OnUnitActiveSec to count from).
      Timer = {
        OnActiveSec = "2min";
        OnUnitActiveSec = cfg.interval;
      };
      Install.WantedBy = [ "timers.target" ];
    };

    systemd.user.services.hermes-board-backup = {
      Unit.Description = "Daily read-only backup of the Kanban board database";
      Service = {
        Type = "oneshot";
        Environment = [ "HERMES_HOME=${config.services.hermes-agent.hermesHome}" ];
        ExecStart = "${backup}/bin/hermes-board-backup";
      };
    };
    systemd.user.timers.hermes-board-backup = {
      Unit.Description = "Run the daily Kanban board database backup";
      Timer = {
        OnCalendar = "daily";
        Persistent = true;
      };
      Install.WantedBy = [ "timers.target" ];
    };
  };
}
