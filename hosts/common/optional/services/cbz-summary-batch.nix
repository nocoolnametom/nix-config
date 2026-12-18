###############################################################################
#
#  cbz-summary-batch - build-cbz-summary over the whole CBZ library, politely
#
#  A service that takes the library's books one at a time from the host that
#  holds them (over SSH, as the account cbz-summary-batch-target.nix makes
#  there), normalizes their tags, summarizes them with build-cbz-summary
#  (Magiv3 here, the vision model on `programs.build-cbz-summary.llmHost`),
#  writes ComicInfo.xml and tags, and copies each book back only if nobody
#  changed it meanwhile. See pkgs/cbz-summary-batch.
#
#  Sharing the machines:
#   - here: lowest CPU and IO priority, `magiThreads` threads, a memory cap;
#     it stops (and systemd starts it again later) when the host's available
#     memory drops below `minFreeMemoryGiB`;
#   - on the model host: before every request it waits until the model server
#     has its model loaded or a free slot, so it never makes it evict another
#     model (build-cbz-summary --share free-slot).
#
#  Content check: a book the age check (the [check] prompt, from nix-secrets)
#  flags is set aside instead: nothing about it is written or kept, and its path
#  and the reason are listed by `cbz-summary-batch --status` for review.
#
#  mode "report" (the default) writes nothing back: start it by hand
#  (`systemctl start cbz-summary-batch`), it does `limit` books, and
#  /var/lib/cbz-summary-batch/report.jsonl says what each would change.
#  mode "write" copies books back, and a daily timer picks up new ones.
#
#  Needs, by hand (see the module's assertions):
#   - sops secret `homelab/cbz-summary-batch/ssh-key` on this host: an OpenSSH
#     ed25519 private key, no passphrase;
#   - its public half in
#     hosts/common/users/<username>/cbz-summary-batch-keys/cbz-summary-batch.pub
#     (read by cbz-summary-batch-target.nix on the library host).
#
###############################################################################
{
  config,
  lib,
  pkgs,
  configVars,
  inputs,
  ...
}:
let
  cfg = config.services.cbz-summary-batch;
  bcs = config.programs.build-cbz-summary;
  user = "cbz-summary-batch";
  keySecret = "homelab/cbz-summary-batch/ssh-key";
  apiKeySecret = "cbz-summary-batch/lemonade-api-key";
  rules = "${inputs.nix-secrets}/assets/manga-tag-rules.json";

  configFile = (pkgs.formats.toml { }).generate "cbz-summary-batch.toml" {
    source = {
      ssh = "${user}@${configVars.networking.subnets.${cfg.sourceHost}.ip}";
      identity = config.sops.secrets.${keySecret}.path;
      inherit (cfg) roots;
    };
    batch = {
      state_dir = cfg.stateDir;
      inherit (cfg) mode limit;
      min_free_memory_gib = cfg.minFreeMemoryGiB;
      rediscover_hours = 24;
    };
    tools = {
      build_cbz_summary = lib.getExe pkgs.build-cbz-summary;
      normalize_cbz_tags = lib.getExe pkgs.normalize-cbz-tags;
      vocabulary = bcs.tagVocabulary;
      inherit rules;
      build_args = [
        "--write-comicinfo"
        "--write-tags"
        "--content-check"
        "--share"
        "free-slot"
        "--min-free-memory"
        (toString cfg.minFreeMemoryGiB)
        "--threads"
        (toString cfg.magiThreads)
        "--key-file"
        config.sops.secrets.${apiKeySecret}.path
        "--tags-min-confidence"
        cfg.tagsMinConfidence
      ]
      ++ lib.optional cfg.removeTags "--remove-tags";
    };
  };
in
{
  imports = [ ../build-cbz-summary.nix ];

  options.services.cbz-summary-batch = {
    enable = lib.mkEnableOption "the CBZ library batch (needs the SSH key and secret in the header first)";
    mode = lib.mkOption {
      type = lib.types.enum [
        "report"
        "write"
      ];
      default = "report";
      description = ''
        "report": write nothing back; run by hand, `limit` books, see
        report.jsonl. "write": copy changed books back, daily timer.
      '';
    };
    limit = lib.mkOption {
      type = lib.types.ints.unsigned;
      default = 50;
      description = "Books per run; 0 for no limit (set it to 0 with mode = \"write\").";
    };
    sourceHost = lib.mkOption {
      type = lib.types.str;
      default = "feanor";
      description = "Host holding the library (its address from configVars.networking.subnets).";
    };
    roots = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ "/var/lib/kavitan-library/Manga" ];
      description = "Folders on `sourceHost` searched for .cbz files.";
    };
    stateDir = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/cbz-summary-batch";
      description = "Queue, work folders, reports and the JSON for search. Persist it.";
    };
    tagsMinConfidence = lib.mkOption {
      type = lib.types.enum [
        "certain"
        "likely"
      ];
      default = "likely";
      description = "Add tags the model finds at this confidence or better (the pilot's likely ones were mostly right).";
    };
    removeTags = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Also remove tags the pages contradict (only the vocabulary's `removable` ones).";
    };
    magiThreads = lib.mkOption {
      type = lib.types.ints.positive;
      default = 8;
      description = "CPU threads for Magiv3.";
    };
    minFreeMemoryGiB = lib.mkOption {
      type = lib.types.ints.unsigned;
      default = 8;
      description = "Stop (and retry `restartAfter` later) when the host has less memory available.";
    };
    memoryMaxGiB = lib.mkOption {
      type = lib.types.ints.positive;
      default = 12;
      description = "Hard memory cap for the service, in GiB (it is slowed from 2/3 of that).";
    };
    restartAfter = lib.mkOption {
      type = lib.types.str;
      default = "30min";
      description = "Wait before starting again after a stop for low memory or a failure.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = bcs.tagVocabulary != null;
        message = "services.cbz-summary-batch needs programs.build-cbz-summary.tagVocabulary.";
      }
      {
        # The batch always runs --content-check, which refuses to run without it.
        assertion = bcs.prompts.content_check_prompt != null;
        message = "services.cbz-summary-batch needs programs.build-cbz-summary.prompts.content_check_prompt (nix-secrets assets/manga-prompts.json).";
      }
    ];

    users.groups.${user} = { };
    users.users.${user} = {
      isSystemUser = true;
      group = user;
      home = cfg.stateDir;
    };

    sops.secrets.${keySecret}.owner = user;
    # The regular Lemonade key, under a second name this user can read (the
    # first is the main user's, for interactive build-cbz-summary).
    sops.secrets.${apiKeySecret} = {
      key = "homelab/lemonade/api-key";
      owner = user;
    };

    # `sudo cbz-summary-batch-status`: the queue by status, and every flagged
    # or failed book with the reason.
    environment.systemPackages = [
      (pkgs.writeShellApplication {
        name = "cbz-summary-batch-status";
        text = ''
          exec ${lib.getExe pkgs.cbz-summary-batch} --config ${configFile} --status
        '';
      })
    ];

    systemd.services.cbz-summary-batch = {
      description = "build-cbz-summary over the CBZ library";
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      environment.HOME = cfg.stateDir;
      # A deploy must not kill a book halfway (deploys are frequent); the next
      # start uses the new version.
      restartIfChanged = false;
      unitConfig.StartLimitIntervalSec = 0;
      serviceConfig = {
        Type = "simple";
        User = user;
        Group = user;
        ExecStart = "${lib.getExe pkgs.cbz-summary-batch} --config ${configFile}";
        StateDirectory = lib.removePrefix "/var/lib/" cfg.stateDir;
        # Exit 75 (low memory) and failures: try again later.
        Restart = "on-failure";
        RestartSec = cfg.restartAfter;
        # Last in line for CPU, disk and memory.
        Nice = 19;
        CPUSchedulingPolicy = "batch";
        CPUWeight = 20;
        IOSchedulingClass = "idle";
        IOWeight = 20;
        MemoryMax = "${toString cfg.memoryMaxGiB}G";
        MemoryHigh = "${toString (cfg.memoryMaxGiB * 2 / 3)}G";
        OOMScoreAdjust = 500;
        NoNewPrivileges = true;
        PrivateTmp = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ReadWritePaths = [ cfg.stateDir ];
      };
    };

    systemd.timers.cbz-summary-batch = lib.mkIf (cfg.mode == "write") {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "daily";
        Persistent = true;
        RandomizedDelaySec = "1h";
      };
    };
  };
}
