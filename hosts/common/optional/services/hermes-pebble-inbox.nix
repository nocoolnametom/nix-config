###############################################################################
#
#  hermes-pebble-inbox - Pebble scouting videos in the Hermes Inbox
#
#  A Hermes Routine (cron job) that puts a note in the Inbox when a scouting
#  video is finished, or one of its cards is blocked. Replying to the note
#  reviews the video. It only announces: the hermes-pebble-scout timer
#  (hermes-system.nix) starts the videos.
#
#  hermes-pebble-inbox.sh decides if there is news, so no model runs when there
#  is none. The Routine itself lives in Hermes's state, where the app can
#  change it; hermes-pebble-inbox-declare.sh creates it and says whose change
#  wins. Hermes runs only scripts inside its own scripts folder, hence the
#  small launcher there.
#
###############################################################################
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.hermes-pebble-inbox;
  hermes = config.services.hermes-system;
  svc = config.services.hermes-agent;
  hermesHome = "${svc.stateDir}/.hermes";
  launcher = "pebble-inbox.sh";

  environment = {
    HOME = hermes.stateDir;
    HERMES_HOME = hermesHome;
    STATE_DIR = "${hermesHome}/pebble-inbox";
    JOB_NAME = cfg.name;
  };
  runtimeInputs = [
    svc.package
    pkgs.coreutils
    pkgs.gnugrep
    pkgs.gnused
    pkgs.jq
    pkgs.systemd
  ];

  check = pkgs.writeShellApplication {
    name = "hermes-pebble-inbox";
    inherit runtimeInputs;
    # The scheduler passes scripts a trimmed environment.
    runtimeEnv = environment // {
      OUTBOX = cfg.outbox;
      COVERED = cfg.coveredFile;
      BUSY_UNIT = "model-trials.service"; # model-trials.nix; no such unit means never busy
    };
    text = builtins.readFile ./hermes-pebble-inbox.sh;
  };
  declare = pkgs.writeShellApplication {
    name = "hermes-pebble-inbox-declare";
    inherit runtimeInputs;
    text = builtins.readFile ./hermes-pebble-inbox-declare.sh;
  };
in
{
  options.services.hermes-pebble-inbox = {
    enable = lib.mkOption {
      type = lib.types.bool;
      default = hermes.enable;
      defaultText = lib.literalExpression "config.services.hermes-system.enable";
      description = "Announce Pebble scouting videos in the Hermes Inbox.";
    };
    name = lib.mkOption {
      type = lib.types.str;
      default = "Pebble video ready";
      description = "The Routine's name in Hermes. It is found by this name, so don't rename it in the app.";
    };
    schedule = lib.mkOption {
      type = lib.types.str;
      default = "every 15m";
      description = "How often to check, as `hermes cron create` takes it. Only used when the Routine is created.";
    };
    outbox = lib.mkOption {
      type = lib.types.str;
      default = "/persist/agent-outbox";
      description = "Folder on the scout host that gets a folder for each finished video.";
    };
    coveredFile = lib.mkOption {
      type = lib.types.str;
      default = "${hermes.projects.root}/pebble-vids/tools/video/scout/covered.jsonl";
      defaultText = lib.literalExpression ''"''${services.hermes-system.projects.root}/pebble-vids/tools/video/scout/covered.jsonl"'';
      description = "The kit's record of covered apps, which has their titles.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = hermes.enable;
        message = "services.hermes-pebble-inbox needs services.hermes-system.";
      }
    ];

    services.hermes-agent.hermesHomeFiles."scripts/${launcher}" = ''
      # Installed by nix-config (hermes-pebble-inbox.nix); edits are overwritten.
      exec ${lib.getExe check}
    '';

    systemd.services.hermes-pebble-inbox-declare = {
      description = "Create the Hermes Routine that announces Pebble videos";
      wantedBy = [ "multi-user.target" ];
      after = [ "hermes-agent.service" ];
      environment = environment // {
        SCHEDULE = cfg.schedule;
        SCRIPT = launcher;
        PROMPT_FILE = ./hermes-pebble-inbox-prompt.md;
      };
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        User = svc.user;
        Group = svc.group;
        UMask = "0007";
        ExecStart = lib.getExe declare;
      };
    };
  };
}
