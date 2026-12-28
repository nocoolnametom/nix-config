###############################################################################
#
#  cbz-summary-batch - build-cbz-summary over the whole CBZ library, politely
#
#  Two services that take the library's books one at a time from the host
#  that holds them (over SSH, as the account cbz-summary-batch-target.nix
#  makes there). See pkgs/cbz-summary-batch.
#   - cbz-summary-batch-magiv: Magiv3 only (on `magivDevice`), keeping its
#     marks for every page beside the book (.magiv/BOOK.json), and adds the
#     Magiv tag in write mode. Fast; it runs ahead.
#   - cbz-summary-batch: books Magiv3 is done for: normalizes their tags,
#     summarizes them with build-cbz-summary (the vision model on
#     `programs.build-cbz-summary.llmHost`), keeps the screenplay beside the
#     book (.screenplay/BOOK.json and .md), writes ComicInfo.xml and tags
#     (including AI Summary when complete), and
#     copies each book back only if nobody changed it meanwhile.
#  Both keep the sidecars in a mirror under `stateDir` too; `sidecars` says
#  whether they also go up to the library ("dry-run" lists what would, in
#  stateDir/sidecars-dry-run.jsonl).
#
#  Sharing the machines:
#   - here: lowest CPU and IO priority, `magiThreads` threads, a memory cap;
#     a stage stops (and systemd starts it again later) when the host's
#     available memory drops below `minFreeMemoryGiB`, and the Magiv3 stage
#     also when the GPU has less than `minFreeGpuGiB` free;
#   - on the model host: before every request it waits until the model server
#     has its model loaded or a free slot, so it never makes it evict another
#     model (build-cbz-summary --share free-slot).
#
#  Content check: a book the age check (the [check] prompt, from nix-secrets,
#  asked of programs.build-cbz-summary.checkModel, a strict model)
#  flags is set aside instead: no summary is written, its sidecars are deleted,
#  and write mode adds Flagged. Its path and reason are listed by
#  `cbz-summary-batch-status` for review. An earlier Magiv tag remains even
#  though its output is gone.
#
#  mode "report" (the default) writes no book back: start the stages by hand
#  (`systemctl start cbz-summary-batch-magiv`, then `cbz-summary-batch`),
#  each does `limit` books, and stateDir/report.jsonl says what each book
#  would change. mode "write" copies books back, and daily timers pick up new
#  ones.
#
#  Needs, by hand (see the module's assertions):
#   - sops secret `homelab/cbz-summary-batch/ssh-key` on this host: an OpenSSH
#     ed25519 private key, no passphrase;
#   - its public half in
#     hosts/common/users/<username>/cbz-summary-batch-keys/cbz-summary-batch.pub
#     (read by cbz-summary-batch-target.nix on the library host, which must
#     allow this host's address).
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
  # Both stages: build-cbz-summary sets up its model connection even with
  # --magi-only, and the config's default key is the main user's.
  magiArgs = [
    "--key-file"
    config.sops.secrets.${apiKeySecret}.path
    "--device"
    cfg.magivDevice
    "--threads"
    (toString cfg.magiThreads)
  ];

  source = "${user}@${configVars.networking.subnets.${cfg.sourceHost}.ip}";

  # Beside stateDir/flagged.jsonl (JSON Lines, so no comments in it): how to
  # review a flagged book and redo it by hand.
  flaggedReadme = pkgs.writeText "cbz-summary-batch-flagged.README" ''
    flagged.jsonl: every book the content check has flagged, one JSON object a
    line ({"date", "path", "reason"}), oldest first. Lines are only added:
    a book queued again keeps its entry. `sudo cbz-summary-batch-status` lists
    the books flagged now.

    A flagged run writes no new summary: its Magiv3 output, sidecars and work
    folder are deleted. In write mode it adds the Flagged tag; any earlier
    ComicInfo.xml summary and Magiv tag remain, even though the Magiv3 output
    is gone. Both stages skip it ("flagged" in state.db). Earlier flagged books
    are not tagged automatically; requeue them to run the check again.

    To review one: read the reason, then the book itself (`path` is on
    ${cfg.sourceHost}).

    To have the batch try one again, with the content check (after a change
    to the check's prompt or model, say):

      sudo cbz-summary-batch-ctl --requeue 'PATH' ['PATH' ...]

    It goes back to the magiv stage (its Magiv3 output was deleted), then the
    screenplay stage, at the next runs. --requeue also redoes selected finished
    or failed books, retaining their Magiv output if available. Stop both stages
    before requeuing; old library sidecars remain until a successful replacement.
    The work folder is cleared when processing begins. In report mode no book is
    written back; in write mode a clean check removes Flagged and the new summary
    replaces only our generated block. A manual redo without the content check
    does not clear Flagged.

    To redo one by hand, without the content check, on this host:

      mkdir -p /var/tmp/flag-review && cd /var/tmp/flag-review
      sudo scp -i ${config.sops.secrets.${keySecret}.path} '${source}:PATH' .
      sudo chown "$USER" BOOK.cbz
      build-cbz-summary -i BOOK.cbz --sidecars --suggest-tags --device ${cfg.magivDevice}

    (PATH as flagged.jsonl gives it; BOOK the file's name.) That writes
    .magiv/BOOK.json and .screenplay/BOOK.json + .md beside the copy, and
    lists the tags it would add; nothing in the library changes. Read
    .screenplay/BOOK.md. To keep the result, copy both folders' files beside
    the book on ${cfg.sourceHost}, owned as its other files are. The batch
    leaves the book alone while it is "flagged" in state.db.

    Delete the copy and its sidecars here afterwards:
      rm -r /var/tmp/flag-review
  '';

  configFile = (pkgs.formats.toml { }).generate "cbz-summary-batch.toml" {
    source = {
      ssh = source;
      identity = config.sops.secrets.${keySecret}.path;
      inherit (cfg) roots;
    };
    batch = {
      state_dir = cfg.stateDir;
      inherit (cfg) mode limit sidecars;
      min_free_memory_gib = cfg.minFreeMemoryGiB;
      min_free_gpu_gib = cfg.minFreeGpuGiB;
      rediscover_hours = 24;
    };
    tools = {
      build_cbz_summary = lib.getExe pkgs.build-cbz-summary;
      normalize_cbz_tags = lib.getExe pkgs.normalize-cbz-tags;
      vocabulary = bcs.tagVocabulary;
      inherit rules;
      magiv_args = magiArgs;
      # magiArgs here too: if a book's .magiv file is stale, this stage runs
      # Magiv3 itself.
      build_args = [
        "--write-comicinfo"
        "--write-tags"
        "--content-check"
        "--share"
        "free-slot"
        "--min-free-memory"
        (toString cfg.minFreeMemoryGiB)
        "--tags-min-confidence"
        cfg.tagsMinConfidence
      ]
      ++ magiArgs
      ++ lib.optional cfg.removeTags "--remove-tags";
    };
  };

  stage = description: args: {
    inherit description;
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
      ExecStart = "${lib.getExe pkgs.cbz-summary-batch} --config ${configFile} ${args}";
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

  timer = lib.mkIf (cfg.mode == "write") {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "daily";
      Persistent = true;
      RandomizedDelaySec = "1h";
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
        "report": write no book back; run by hand, `limit` books, see
        report.jsonl. "write": copy changed books back, daily timers.
      '';
    };
    sidecars = lib.mkOption {
      type = lib.types.enum [
        "dry-run"
        "write"
      ];
      default = "dry-run";
      description = ''
        "write": upload each book's .magiv and .screenplay files to the
        library, beside the book (and delete a flagged book's). "dry-run":
        keep them in stateDir/mirror only and list what would be uploaded in
        stateDir/sidecars-dry-run.jsonl; switching to "write" uploads those
        on the next run (or `cbz-summary-batch --config ... --sync`).
      '';
    };
    limit = lib.mkOption {
      type = lib.types.ints.unsigned;
      default = 50;
      description = "Books per run of each stage; 0 for no limit (set it to 0 with mode = \"write\").";
    };
    sourceHost = lib.mkOption {
      type = lib.types.str;
      default = "feanor";
      description = "Host holding the library (its address from configVars.networking.subnets).";
    };
    roots = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      # The Syncthing folder itself: feanor's /var/lib/kavitan-library is a
      # read-only bind of its Private folder.
      default = [ "/silmaril/syncthing/Sync/Library/Private/Manga" ];
      description = "Folders on `sourceHost` searched for .cbz files; writable ones, for write mode and sidecars.";
    };
    stateDir = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/cbz-summary-batch";
      description = "Queue, sidecar mirror, work folders, reports and the JSON for search. Persist it.";
    };
    tagsMinConfidence = lib.mkOption {
      type = lib.types.enum [
        "certain"
        "likely"
      ];
      default = "certain";
      description = ''
        Add tags the model finds at this confidence or better. "certain" (the owner's
        choice after the pilot review): likely ones stay out of ComicInfo.xml and are
        listed, marked "only likely", at the end of .screenplay/BOOK.md.
      '';
    };
    removeTags = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Also remove tags the pages contradict (only the vocabulary's `removable` ones).";
    };
    magivDevice = lib.mkOption {
      type = lib.types.str;
      default = "cpu";
      example = "gpu";
      description = ''
        Where Magiv3 runs: "cpu", or "gpu" for the machine's GPU (AMD under
        ROCm or NVIDIA; needs a GPU build of torch in this host's package set).
      '';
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
    minFreeGpuGiB = lib.mkOption {
      type = lib.types.ints.unsigned;
      default = 8;
      description = ''
        The Magiv3 stage stops (and retries `restartAfter` later) when the GPU
        has less memory free (on unified memory, no more than the host's
        available memory counts). Magiv3 uses about 3 GiB. 0: no check.
      '';
    };
    memoryMaxGiB = lib.mkOption {
      type = lib.types.ints.positive;
      default = 12;
      description = "Hard memory cap for each stage's service, in GiB (it is slowed from 2/3 of that).";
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

    # `sudo cbz-summary-batch-status`: both stages' queues by status, and every
    # flagged or failed book with the reason. `sudo cbz-summary-batch-ctl ARGS`
    # runs the batch as its user with this config (--sync, --move-root, ...).
    environment.systemPackages = [
      (pkgs.writeShellApplication {
        name = "cbz-summary-batch-status";
        text = ''
          ${lib.getExe pkgs.cbz-summary-batch} --config ${configFile} --status
          echo "how to review a flagged book or redo it by hand: ${cfg.stateDir}/flagged.README"
        '';
      })
      (pkgs.writeShellApplication {
        name = "cbz-summary-batch-ctl";
        text = ''
          exec ${pkgs.util-linux}/bin/setpriv --reuid=${user} --regid=${user} --init-groups \
            ${pkgs.coreutils}/bin/env HOME=${cfg.stateDir} ${lib.getExe pkgs.cbz-summary-batch} --config ${configFile} "$@"
        '';
      })
    ];

    systemd.tmpfiles.rules = [ "L+ ${cfg.stateDir}/flagged.README - - - - ${flaggedReadme}" ];

    systemd.services.cbz-summary-batch-magiv = stage "build-cbz-summary over the CBZ library: Magiv3" "--stage magiv";
    systemd.services.cbz-summary-batch = stage "build-cbz-summary over the CBZ library: screenplays" "--stage screenplay";
    systemd.timers.cbz-summary-batch-magiv = timer;
    systemd.timers.cbz-summary-batch = timer;
  };
}
