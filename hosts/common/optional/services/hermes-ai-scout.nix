###############################################################################
#
#  hermes-ai-scout - what is new for the local AI setup, weekly in the Inbox
#
#  A timer reads the feeds of a private watchlist and gives what is new to the
#  Hermes `researcher` profile as one card (hermes-ai-scout.py, which describes
#  the watchlist). The researcher checks claims against their sources, may ask
#  for one model trial (model-trials.nix) and writes a report. A Routine
#  without a model (hermes-ai-scout-inbox.sh) posts it in the Hermes Inbox.
#
#  The researcher does it, not the lab profile, which has no web access on
#  purpose. Its shell has no credentials.
#
#  Everything is in `dir`: items-DATE.md, report-DATE.md, ledger.jsonl (what was
#  checked) and state.json. Run it by hand: systemctl start hermes-ai-scout
#
###############################################################################
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.hermes-ai-scout;
  hermes = config.services.hermes-system;
  svc = config.services.hermes-agent;
  hermesHome = "${svc.stateDir}/.hermes";
  launcher = "ai-scout-inbox.sh";

  inbox = pkgs.writeShellApplication {
    name = "hermes-ai-scout-inbox";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.findutils
      pkgs.gnugrep
    ];
    # The scheduler passes scripts a trimmed environment.
    runtimeEnv.DIR = cfg.dir;
    text = builtins.readFile ./hermes-ai-scout-inbox.sh;
  };
  # Made once. Whatever the owner then does with it in the app, deleting it
  # included, stays; to get it back, delete the marker and start this unit.
  declare = pkgs.writeShellApplication {
    name = "hermes-ai-scout-declare";
    runtimeInputs = [ svc.package ];
    text = ''
      marker=${cfg.dir}/routine-made
      [ ! -e "$marker" ] || exit 0
      hermes cron create "every 30m" --name ${lib.escapeShellArg cfg.name} --deliver inbox \
        --no-agent --script ${launcher} --no-wrap-response
      mkdir -p ${cfg.dir}
      touch "$marker"
    '';
  };

  asHermes = {
    Type = "oneshot";
    User = svc.user;
    Group = svc.group;
    UMask = "0007";
  };
  environment = {
    HOME = hermes.stateDir;
    HERMES_HOME = hermesHome;
  };
in
{
  options.services.hermes-ai-scout = {
    enable = lib.mkEnableOption "the weekly report on what is new for the local AI setup";
    watchlist = lib.mkOption {
      type = lib.types.path;
      example = lib.literalExpression ''"''${inputs.some-private-input}/assets/ai-scout-watchlist.json"'';
      description = "JSON file naming what to read, see hermes-ai-scout.py. It says what the owner follows, so it belongs in a private input.";
    };
    schedule = lib.mkOption {
      type = lib.types.str;
      default = "Sat 09:00";
      description = "When to look, as systemd's OnCalendar. Daytime: model trials and batches have the night.";
    };
    dir = lib.mkOption {
      type = lib.types.str;
      default = "${hermes.projects.root}/ai-scout";
      defaultText = lib.literalExpression ''"''${services.hermes-system.projects.root}/ai-scout"'';
      description = "Folder for items, reports and the ledger. The researcher's shell must be able to write it.";
    };
    name = lib.mkOption {
      type = lib.types.str;
      default = "AI scout report";
      description = "The Routine's name in Hermes.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = hermes.enable;
        message = "services.hermes-ai-scout needs services.hermes-system.";
      }
      {
        assertion = builtins.pathExists cfg.watchlist;
        message = "services.hermes-ai-scout.watchlist: ${toString cfg.watchlist} does not exist";
      }
    ];

    services.hermes-agent.hermesHomeFiles."scripts/${launcher}" = ''
      # Installed by nix-config (hermes-ai-scout.nix); edits are overwritten.
      exec ${lib.getExe inbox}
    '';

    systemd.services.hermes-ai-scout = {
      description = "Collect what is new for the local AI setup and make the researcher's card";
      wants = [ "network-online.target" ];
      after = [
        "network-online.target"
        "hermes-agent.service"
      ];
      path = [ svc.package ];
      environment = environment // {
        DIR = cfg.dir;
        WATCHLIST = "${cfg.watchlist}";
        CARD_BODY = ./hermes-ai-scout-card.md;
      };
      serviceConfig = asHermes // {
        ExecStart = "${pkgs.python3.interpreter} -I ${./hermes-ai-scout.py}";
      };
    };
    systemd.timers.hermes-ai-scout = {
      description = "Weekly look at what is new for the local AI setup";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = cfg.schedule;
        Persistent = true;
      };
    };

    systemd.services.hermes-ai-scout-declare = {
      description = "Create the Hermes Routine that posts the AI scout's reports";
      wantedBy = [ "multi-user.target" ];
      after = [ "hermes-agent.service" ];
      inherit environment;
      serviceConfig = asHermes // {
        RemainAfterExit = true;
        ExecStart = lib.getExe declare;
      };
    };
  };
}
