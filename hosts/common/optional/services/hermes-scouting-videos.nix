###############################################################################
#
#  hermes-scouting-videos - Hermes makes a Pebble scouting video on a schedule
#
#  A timer puts the next video on the Hermes board as four chained cards for
#  the offline `lab` profile. The instructions, the kit and the owner's
#  reviews are in the pebble-vids clone (services.hermes-system.projects), so
#  they change with a push to that repo, not a rebuild. hermes-scouting-videos.sh
#  says when it creates nothing: most often, the last video isn't reviewed yet.
#
#  The work itself happens on bill (hosts/bill, services.agent-target): the
#  finished video goes to that host's `outbox`, which the owner can read.
#
#  Start one early: systemctl start hermes-scouting-videos
#
###############################################################################
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.hermes-scouting-videos;
  hermes = config.services.hermes-system;
  svc = config.services.hermes-agent;
  roles = pkgs.my-sd-models.machinePrimaryLLMs;
  listed = lib.removePrefix "user."; # as Lemonade's /models names it

  script = pkgs.writeShellApplication {
    name = "hermes-scouting-videos";
    runtimeInputs = [
      svc.package
      pkgs.coreutils
      pkgs.gnugrep
      pkgs.jq
    ];
    text = builtins.readFile ./hermes-scouting-videos.sh;
  };
in
{
  options.services.hermes-scouting-videos = {
    enable = lib.mkOption {
      type = lib.types.bool;
      default = hermes.enable;
      defaultText = lib.literalExpression "config.services.hermes-system.enable";
      description = "Create cards for scouting videos on a schedule.";
    };
    schedule = lib.mkOption {
      type = lib.types.str;
      default = "Fri 22:00";
      description = "systemd OnCalendar expression. A video takes about ten hours of model time.";
    };
    kitDir = lib.mkOption {
      type = lib.types.str;
      default = "${hermes.projects.root}/pebble-vids/tools/video/scout";
      defaultText = lib.literalExpression ''"''${services.hermes-system.projects.root}/pebble-vids/tools/video/scout"'';
      description = "The kit, holding cards/1.md to 4.md and reviews.md.";
    };
    assignee = lib.mkOption {
      type = lib.types.str;
      default = "lab";
      description = "Hermes profile that gets the cards. It should have no remote models and no web tools.";
    };
    provider = lib.mkOption {
      type = lib.types.str;
      default = "lemonade-local";
      description = "The profile's provider that serves both models.";
    };
    writerModel = lib.mkOption {
      type = lib.types.str;
      default = "bill.${listed (roles.bill.videoWriter or roles.bill.worker)}";
      defaultText = lib.literalExpression "bill's videoWriter role, through this host's Lemonade";
      description = "Model for the record, write and build cards.";
    };
    checkerModel = lib.mkOption {
      type = lib.types.str;
      default = listed (roles.barliman.videoChecker or roles.barliman.hermes);
      defaultText = lib.literalExpression "barliman's videoChecker role";
      description = "Model for the checking card: another family than the writer's.";
    };
    maxRuntimeSeconds = lib.mkOption {
      type = lib.types.ints.positive;
      default = 21600;
      description = "Time limit of each card. Under 4 hours, finished work timed out before it was reported.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = hermes.enable;
        message = "services.hermes-scouting-videos needs services.hermes-system.";
      }
      {
        assertion = cfg.writerModel != cfg.checkerModel;
        message = "services.hermes-scouting-videos: the checker must not be the model that wrote the video.";
      }
    ];

    systemd.services.hermes-scouting-videos = {
      description = "Queue the next Pebble scouting video on the Hermes board";
      after = [ "hermes-agent.service" ];
      environment = {
        HOME = hermes.stateDir;
        HERMES_HOME = "${svc.stateDir}/.hermes";
        # As for every process that creates cards (hermes-system.nix, scratchEnv).
        HERMES_KANBAN_WORKSPACES_ROOT = "${hermes.projects.root}/.kanban-workspaces";
        CARDS_DIR = "${cfg.kitDir}/cards";
        REVIEWS_FILE = "${cfg.kitDir}/reviews.md";
        WRITER_MODEL = cfg.writerModel;
        CHECKER_MODEL = cfg.checkerModel;
        PROVIDER = cfg.provider;
        ASSIGNEE = cfg.assignee;
        MAX_RUNTIME = toString cfg.maxRuntimeSeconds;
      };
      serviceConfig = {
        Type = "oneshot";
        User = svc.user;
        Group = svc.group;
        SupplementaryGroups = [ hermes.projects.group ];
        UMask = "0007";
        ExecStart = lib.getExe script;
      };
    };
    systemd.timers.hermes-scouting-videos = {
      description = "Queue a Pebble scouting video for Hermes";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = cfg.schedule;
        Persistent = true;
      };
    };
  };
}
