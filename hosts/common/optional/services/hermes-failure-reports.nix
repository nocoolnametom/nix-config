###############################################################################
#
#  hermes-failure-reports - failed units become cards, and a morning note
#
#  Every server posts a failed unit to a private ntfy topic ten minutes after
#  the failure (systemd-failure-alert.nix, `report`). Here, on the Hermes host:
#
#    collect  every two hours: read the topic, group by host and unit, and give
#             the `worker` profile one card for each that this repo may be able
#             to fix, for hosts in `cardHosts` and at most `maxCards` a day.
#             The worker opens a pull request or says why there is none.
#    note     07:00: what failed since yesterday and what became of it, posted
#             in the Hermes Inbox by a Routine whose model has no tools.
#             Nothing after a quiet night.
#
#  Nobody restarts, deploys or merges anything; the pull request goes through
#  the usual review. Pushover and email stay the urgent way.
#
#  Off until nix-secrets names the topic (ntfy.topics.service-failures).
#  Everything is in `dir`. By hand: systemctl start hermes-failure-collect
#
###############################################################################
{
  config,
  lib,
  pkgs,
  configVars,
  ...
}:
let
  cfg = config.services.hermes-failure-reports;
  hermes = config.services.hermes-system;
  svc = config.services.hermes-agent;
  hermesHome = "${svc.stateDir}/.hermes";
  launcher = "failure-reports-inbox.sh";
  account = "hermes-agent";

  inbox = pkgs.writeShellApplication {
    name = "hermes-failure-reports-inbox";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.findutils
      pkgs.gnugrep
      pkgs.jq
      pkgs.systemd
    ];
    # The scheduler passes scripts a trimmed environment.
    runtimeEnv = {
      DIR = cfg.dir;
      JOBS = "${hermesHome}/cron/jobs.json";
      JOB_NAME = cfg.name;
      BUSY_UNIT = "model-trials.service"; # no such unit means never busy
      TITLE = cfg.name;
      IDEAS = "0";
    };
    text = builtins.readFile ./hermes-ai-scout-inbox.sh;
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
  reader = command: {
    wants = [ "network-online.target" ];
    after = [
      "network-online.target"
      "hermes-agent.service"
    ];
    path = [ svc.package ];
    environment = environment // {
      DIR = cfg.dir;
      NTFY_URL = "https://${configVars.networking.subdomains.ntfy}.${configVars.homeDomain}";
      NTFY_TOPIC = cfg.topic;
      NTFY_USER = account;
      NTFY_PASSWORD_FILE = "%d/password";
      CARD_BODY = ./hermes-failure-reports-card.md;
      CARD_HOSTS = builtins.toJSON cfg.cardHosts;
      IGNORE = builtins.toJSON cfg.ignore;
      MAX_CARDS = toString cfg.maxCards;
      REPO = "${hermes.projects.root}/nix-config";
    };
    serviceConfig = asHermes // {
      ExecStart = "${lib.getExe pkgs.failure-report} ${command}";
      LoadCredential = "password:${config.sops.secrets."ntfy/${account}".path}";
    };
  };
in
{
  options.services.hermes-failure-reports = {
    topic = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = configVars.ntfy.topics.service-failures or null;
      defaultText = lib.literalExpression "configVars.ntfy.topics.service-failures or null";
      description = "ntfy topic the servers report to. Null turns this off.";
    };
    cardHosts = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "durin" ];
      description = "Hosts whose failures become cards. The note covers every host.";
    };
    ignore = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [
        "nix-gc.service"
        "smeagol example.service"
      ];
      description = "Units to leave out everywhere, or on one host (`host unit`).";
    };
    maxCards = lib.mkOption {
      type = lib.types.ints.unsigned;
      default = 3;
      description = "Most cards in 24 hours.";
    };
    dir = lib.mkOption {
      type = lib.types.str;
      default = "${svc.stateDir}/failure-reports";
      defaultText = lib.literalExpression ''"''${services.hermes-agent.stateDir}/failure-reports"'';
      description = "Folder for the state and the notes. It holds log lines, so the agents' shell has no access; a card carries what it needs.";
    };
    name = lib.mkOption {
      type = lib.types.str;
      default = "Overnight failures";
      description = "The Routine's name in Hermes, and the note's heading.";
    };
  };

  config = lib.mkIf (cfg.topic != null) {
    assertions = [
      {
        assertion = hermes.enable;
        message = "services.hermes-failure-reports needs services.hermes-system.";
      }
    ];

    services.hermes-agent.hermesHomeFiles."scripts/${launcher}" = ''
      # Installed by nix-config (hermes-failure-reports.nix); edits are overwritten.
      exec ${lib.getExe inbox}
    '';

    systemd.services.hermes-failure-collect = reader "collect" // {
      description = "Collect reports of failed units and make cards";
    };
    systemd.timers.hermes-failure-collect = {
      wantedBy = [ "timers.target" ];
      # ntfy keeps a message for 12 hours.
      timerConfig.OnCalendar = "*-*-* 00/2:30";
    };
    systemd.services.hermes-failure-note = reader "note" // {
      description = "Write the morning note about failed units";
    };
    systemd.timers.hermes-failure-note = {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "*-*-* 07:00";
        Persistent = true;
      };
    };

    systemd.services.hermes-failure-declare = {
      description = "Create the Hermes Routine that posts the note about failed units";
      wantedBy = [ "multi-user.target" ];
      after = [ "hermes-agent.service" ];
      environment = environment // {
        MARKER = "${cfg.dir}/routine-made";
        JOB_NAME = cfg.name;
        SCRIPT = launcher;
        PROMPT_FILE = ./hermes-failure-reports-prompt.md;
      };
      serviceConfig = asHermes // {
        RemainAfterExit = true;
        ExecStart = "${svc.package.hermesVenv}/bin/python3 ${./hermes-ai-scout-declare.py}";
      };
    };
  };
}
