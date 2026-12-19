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
#     The "events" check (built-in, always on) pages the card-level events
#     Hermes itself does not page: it runs `hermes kanban list --json` and
#     reports one line per card whose status is blocked or review; a blocked
#     review with an active follow-up chain is reported as the chain (with
#     per-card statuses) instead of as "stuck waiting on Tom"
#     (a task that blocks or asks for review only appends an event to its
#     own board; there is no ntfy/notification path for it upstream), so a
#     stuck or review-pending card reaches the phone via the same findings
#     pipeline as the liveness checks above.
#     A blocked card's line also says what it waits for: its question with
#     the commands to answer it, or that it was created blocked and only
#     needs releasing.
#
#     The "assignee" check (built-in, always on) catches cards the dispatcher
#     can never run and says so: a card that is not done or archived whose
#     assignee is not a profile in `hermes profile list` (e.g. the profile was
#     deleted after the card was created — the card then sits silently forever
#     and nothing on the board reports it), or is empty while ready (a ready
#     card with no assignee is never picked up). Each such card is one finding,
#     so the board watch pages Tom once.
#
#     Dedupe is "state, not history": after every run seen.txt holds
#     exactly the finding keys present in that run (the first run still
#     only writes the baseline and pages no one). A finding that clears and
#     later comes back therefore alerts again, which the events check needs
#     (a card that unblocks and re-blocks is a new event), and is harmless
#     for the liveness checks (a flapping gateway re-alerts per flap, which
#     is what a liveness alert should do).
#
#    hermes-board-backup  daily (OnCalendar): a read-only sqlite3 .backup of
#      kanban.db into `backup.dir`, keeping the newest `backup.keep`. The
#      board database is local-only state (the 2026-12-06 wipe nearly lost
#      it; a purge would have been unrecoverable).
#
#  Card-level events (blocked / review-requested) are covered by the
#  built-in "events" check above (card H1); other card transitions are not.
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

  # The Hermes package, providing the `hermes` CLI the events check runs. In
  # system mode that is the system service's package (osConfig); in user mode
  # it is the Home Manager one (config). Either is fine — the check only
  # needs the `hermes kanban list` subcommand.
  hermesPkg =
    if osConfig.services ? hermes-agent && osConfig.services.hermes-agent ? package then
      osConfig.services.hermes-agent.package
    else if config.services ? hermes-agent && config.services.hermes-agent ? package then
      config.services.hermes-agent.package
    else
      null;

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
      # The PR watch (hermes-git-publish.nix) hands review comments to cards;
      # when its runs fail, comments go unanswered with no other sign
      # (2026-12-15: "Argument list too long" for 75 min).
      if [ "$(systemctl "''${HERMES_GATEWAY_SCOPE:---user}" is-failed hermes-pr-watch 2>/dev/null)" = failed ]; then
        add "hermes-pr-watch failed: review comments are not reaching cards (journalctl -u hermes-pr-watch)"
      fi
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
      #    which change on every run. seen.txt is "state, not history": after
      #    each run it holds exactly the keys present in that run, so a
      #    finding that clears and later comes back alerts again (a card that
      #    unblocks and re-blocks is a new event). The first run (no seen.txt
      #    yet, even with nothing found) only writes the baseline: the board
      #    already carries old findings that must not page anyone.
      keys=$(printf '%s' "$findings" | sed -E 's/ (elapsed|idle)=[0-9]+m//g' | sort -u)

      if [ ! -f "$seen" ]; then
        printf '%s\n' "$keys" | grep -v '^$' >"$seen" || true
        echo "hermes-board-watch: baseline of $(grep -c . "$seen" || true) finding(s) written to $seen; nothing sent"
        exit 0
      fi
      new=$(printf '%s\n' "$keys" | grep -v '^$' | grep -vxF -f "$seen" || true)

      # Replace seen.txt with exactly this run's keys (not append), so a
      # finding that was seen, cleared, and returned is "new" again.
      printf '%s\n' "$keys" | grep -v '^$' >"$seen" || true

      [ -n "$new" ] || exit 0

      # 3. New findings (already in seen.txt above): log them, and send them
      #    as one ntfy message when ntfy is configured.
      echo "hermes-board-watch: $(grep -c . <<<"$new") new finding(s):"
      printf '%s\n' "$new"
      url=${lib.escapeShellArg (toString cfg.ntfy.url)}
      topic=${lib.escapeShellArg (toString cfg.ntfy.topic)}
      if [ -n "$url" ] && [ -n "$topic" ]; then
        # user:pass -> Basic auth, anything else -> Bearer (as Hermes's ntfy
        # adapter reads NTFY_TOKEN). The header goes through a file
        # descriptor, not argv, so the secret never shows up in ps.
        # An empty line adds no header.
        authhdr=""
        case "''${NTFY_TOKEN:-}" in
          "") ;;
          *:*) authhdr="Authorization: Basic $(printf '%s' "$NTFY_TOKEN" | base64 -w0)" ;;
          *) authhdr="Authorization: Bearer $NTFY_TOKEN" ;;
        esac
        if ! curl -fsS --max-time 30 -o /dev/null -H "Title: Hermes board watch" \
          -H @<(printf '%s\n' "$authhdr") \
          --data-binary "$(head -c 3500 <<<"$new")" "$url/$topic"; then
          echo "hermes-board-watch: ntfy publish failed; the findings are only in this log" >&2
          exit 1
        fi
      fi
    '';
  };

  # The "events" check: one line per card whose status is blocked or review.
  # Hermes appends a board event when a task blocks or asks for review but has
  # no notification path for it, so the watch pages these like any other
  # finding. Runs `hermes kanban list --json` (the CLI is on PATH in system
  # mode via hermes-system, and on the user's PATH in user mode); the Hermes
  # package is a runtimeInput so the events check works even without a
  # separate hermes on PATH.
  events = pkgs.writeShellApplication {
    name = "hermes-board-watch-events";
    runtimeInputs = [
      pkgs.bash
      pkgs.coreutils
      pkgs.jq
    ]
    ++ lib.optional (hermesPkg != null) hermesPkg;
    text = ''
      # The Hermes package (a runtimeInput) puts `hermes` on PATH, so this
      # works whether the check runs as a user unit or a system unit under
      # hermes-system.
      # A board that can't be read must not look like an empty one: exit 2,
      # which the watch reports as "check failed" (exit 1 means findings).
      board=$(hermes kanban list --json) || {
        echo "hermes kanban list failed" >&2
        exit 2
      }
      # One line per blocked or review card: <status> <id> <assignee|-> <title>,
      # then for a blocked card what it waits for, so the page says what is
      # being asked. A card created blocked (reason "initial_status") only
      # waits to be released; any other reason is the card's question. The
      # reason is the same on every run while the card stays blocked, so the
      # line stays one dedupe key.
      jq -r <<<"$board" '.[] | select(.status == "review") | "review \(.id) \(.assignee // "-") \(.title)"'
      for id in $(jq -r '.[] | select(.status == "blocked") | .id' <<<"$board"); do
        card=$(hermes kanban show "$id" --json) || {
          echo "hermes kanban show $id failed" >&2
          exit 2
        }
        # A review that already got a follow-up chain (a "Follow-up chain
        # created" comment) is NOT stuck waiting on Tom: it is reported as the
        # chain, with each chain card's status and the superseded old test/PR.
        # A needs-tom block (no chain comment) keeps the "asks" line below.
        chain=$(jq -r '
          ([.events[]? | select(.kind == "commented") | .payload.body // "" | scan("Follow-up chain created: ([^.]+)")] | flatten | last // empty)
        ' <<<"$card")
        if [ -n "$chain" ]; then
          chain_status=""
          for c in $(echo "$chain" | sed -E 's/->/ /g; s/^ +| +$//g' | tr ' ' '\n'); do
            sc=$(hermes kanban show "$c" --json 2>/dev/null | jq -r '.task.status // "unknown"' || true)
            chain_status="$chain_status $c:''${sc:-unknown}"
          done
          jq -r --arg id "$id" --arg chain "$chain" --arg chain_status "$chain_status" '
            .task as $t
            | "blocked \($id) \($t.assignee // "-") \($t.title) -- follow-up chain \($chain) --\($chain_status) -- old test/PR superseded; do not run it"
          ' <<<"$card"
          continue
        fi
        jq -r --arg id "$id" '
          .task as $t
          | ((.events[]? | select(.kind == "blocked") | .payload.reason) // ( .events[]? | select(.kind == "commented") | .payload.body | capture("VERDICT: (?<v>.+)")?.v // "" )) as $why
          | "blocked \($id) \($t.assignee // "-") \($t.title) -- "
            + (if $why == "" or $why == "initial_status"
               then "created blocked, waiting to be released: hermes kanban unblock \($id)"
               else "asks: \($why | gsub("\\s+"; " ") | .[0:300]) -- answer: hermes kanban comment \($id) \"...\"; hermes kanban unblock \($id)"
               end)
        ' <<<"$card"
      done
    '';
  };

  # The "assignee" check: one line per card that the dispatcher can never run.
  # A card not done or archived whose assignee is not a profile in
  # `hermes profile list` (the profile was deleted, e.g. "coder"/"coordinator"
  # were deleted 2026-12-07 — any card still naming them sits silently forever)
  # or is empty while ready (a ready card with no assignee is never picked up).
  # Each such card is a finding so the board watch pages Tom once.
  #
  # Both `hermes` calls are hard failures (exit 2, which the watch reports as
  # "check failed"): a board or profile list that can't be read must not look
  # like an empty one, or every card would be flagged as missing a profile.
  # A healthy Hermes always has at least the "default" profile, so an empty
  # profile list is treated the same way.
  assignee = pkgs.writeShellApplication {
    name = "hermes-board-watch-assignee";
    # Everything the script calls: the watch unit's PATH has only coreutils,
    # findutils, grep, sed and systemd (no awk).
    runtimeInputs = [
      pkgs.bash
      pkgs.coreutils
      pkgs.gawk
      pkgs.gnugrep
      pkgs.gnused
      pkgs.jq
    ]
    ++ lib.optional (hermesPkg != null) hermesPkg;
    text = ''
      # The Hermes package (a runtimeInput) puts `hermes` on PATH, so this
      # works whether the check runs as a user unit or a system unit under
      # hermes-system.

      # Existing profiles, one name per line. `hermes profile list` is a human
      # table: two-char active marker, then the name left-justified. Take the
      # first field and strip the active-profile diamond; skip the header
      # (box-drawing chars), "No profiles found." and blank lines.
      prof_out=$(hermes profile list 2>/dev/null) || {
        echo "hermes profile list failed" >&2
        exit 2
      }
      # "No profiles found." is a sentinel, not a profile table: parsing it
      # would yield "No"/"profiles"/"found." as bogus names. Treat it the same
      # as an empty list (the check is looking at the wrong Hermes home).
      if grep -q 'No profiles found' <<<"$prof_out"; then
        echo "hermes profile list returned no profiles" >&2
        exit 2
      fi
      profiles=$(printf '%s\n' "$prof_out" \
        | awk 'NF>0 { print $1 }' \
        | sed -E 's/^[^A-Za-z0-9]//; s/◆//g' \
        | grep -E '^[A-Za-z0-9._-]+$' \
        | sort -u)
      if [ -z "$profiles" ]; then
        # A real Hermes home always has at least the default profile; an empty
        # list means the check is looking at the wrong home, and flagging every
        # card as "missing profile" would page a false alarm. Report failure.
        echo "hermes profile list returned no profiles" >&2
        exit 2
      fi

      board=$(hermes kanban list --json) || {
        echo "hermes kanban list failed" >&2
        exit 2
      }

      # One line per card the dispatcher can never run: <status> <id>
      # <assignee|-> <title>. A card is a finding when it is not done or
      # archived AND (its assignee is empty while ready, or its (non-empty)
      # assignee is not one of the existing profiles).
      jq -r --arg profiles "$profiles" '
        ($profiles | split("\n") | map(select(length > 0))) as $ps
        | .[]
        | select(.status != "done" and .status != "archived")
        | .assignee as $a
        | select(
            ((($a // "") == "") and .status == "ready")
            or (((($a // "") != "")) and (($a | IN($ps[])) | not))
          )
        | "\(.status) \(.id) \($a // "-") \(.title)"
      ' <<<"$board"
    '';
  };

  # The "prs" check: one line per pull request Hermes opened that is still
  # open, so a new one pages the phone once (the finding stays the same until
  # the PR closes, and the watch only sends new lines). Without it the only
  # sign of a new PR was GitHub's own notification, which depends on the
  # owner's settings there. The list is hermes-git-publish's: git_publish
  # writes prs/<repo>__<n>.json when it opens a PR, and hermes-pr-watch moves
  # the file to prs/closed/ once the PR is merged or closed. Same user and
  # XDG_STATE_HOME as this watch, in user and system mode alike.
  prs = pkgs.writeShellApplication {
    name = "hermes-board-watch-prs";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.jq
    ];
    text = ''
      dir=''${XDG_STATE_HOME:-$HOME/.local/state}/hermes-git-publish/prs
      shopt -s nullglob
      for f in "$dir"/*.json; do
        jq -r '"pull request open, waiting for your review: \(.url) (card \(.card // "-"))"' "$f"
      done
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
      default = [
        # Built-in events check (H1): blocked / review cards page the phone.
        # lib.getExe: checks are executable file paths, events is a package.
        (lib.getExe events)
        # Built-in assignee check (G2): cards whose assignee is a deleted or
        # missing profile (or empty while ready) never run and page the phone.
        (lib.getExe assignee)
        # Built-in prs check: each new pull request Hermes opens pages once.
        (lib.getExe prs)
      ]
      ++ lib.map (rel: "${config.services.hermes-build-team.skillsDir}/devops/${rel}/check.sh") [
        "stall-watch"
        "board-checks"
      ];
      defaultText = "built-in events, assignee and prs checks ++ map (rel: <hermes-build-team.skillsDir>/devops/\${rel}/check.sh) [ \"stall-watch\" \"board-checks\" ]";
      description = ''
        Check scripts to run, each printing one line per finding. The
        built-in events check (blocked / review cards), assignee check
        (cards the dispatcher can never run) and prs check (open pull
        requests Hermes opened) are always first.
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
        description = "Path to an env file with NTFY_TOKEN: `user:pass` is sent as Basic auth, anything else as a Bearer token.";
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
      default = {
        inherit
          watch
          backup
          events
          assignee
          ;
      };
      description = "The watch, backup, events and assignee scripts, for hermes-system.nix.";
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
