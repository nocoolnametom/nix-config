###############################################################################
#
#  cbz-summary-batch - build-cbz-summary over the whole CBZ library, politely
#
#  Services that take the library's books one at a time from the host
#  that holds them (over SSH, as the account cbz-summary-batch-target.nix
#  makes there). See pkgs/cbz-summary-batch.
#   - cbz-summary-batch-magiv: Magiv3 only (on `magivDevice`), keeping its
#     marks for every page beside the book (.magiv/BOOK.json), and adds the
#     Magiv tag in write mode. Fast; it runs ahead, by `magivMaxAhead` books
#     at most: then it ends, and its daily timer starts it again.
#   - cbz-summary-batch: books Magiv3 is done for: normalizes their tags,
#     summarizes them with build-cbz-summary (the vision model on
#     `programs.build-cbz-summary.llmHost`), keeps the screenplay beside the
#     book (.screenplay/BOOK.json and .md), writes ComicInfo.xml and tags
#     (including AI Summary when complete), and
#     copies each book back only if nobody changed it meanwhile.
#   - cbz-summary-batch-2 and on, with `workers` above 1: the same beside it,
#     never in the same folder. They start, stop and restart with
#     cbz-summary-batch, so that is the only name to use.
#  They keep the sidecars in a mirror under `stateDir` too; `sidecars` says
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
#     model (build-cbz-summary --share free-slot), and while the ComfyUI at
#     `waitForRendersAt` renders.
#
#  Flagged books: the configured check judges the finished summary. A positive
#  or uncertain result adds Flagged in write mode and retains the summary and
#  sidecars for review. `cbz-summary-batch-status` lists them (see flagged.README).
#  Each stage holds a persistent per-book reservation on the source host through
#  its queue update, or until it is stopped. A reserved book and the rest of its
#  folder wait without using an attempt; recovery of an abandoned reservation is
#  documented in cbz-summary-batch-target.nix.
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
#     allow this host's address);
#   - a queue, stateDir/state.db: the stages don't start without one, so a new
#     host or a lost state folder doesn't quietly begin the library again.
#     Moving hosts: stop both stages, copy stateDir (owned by this host's
#     cbz-summary-batch user; the numeric ids differ between hosts), then start
#     them. Starting afresh: `sudo cbz-summary-batch-ctl --discover`.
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
  rules = "${inputs.private-ai-sources.assets.manga.tagRules}";
  # Every stage: build-cbz-summary sets up its model connection even with
  # --magi-only, and the config's default key is the main user's.
  keyArgs = [
    "--key-file"
    config.sops.secrets.${apiKeySecret}.path
  ];
  magiArgs = keyArgs ++ [
    "--device"
    cfg.magivDevice
    "--threads"
    (toString cfg.magiThreads)
  ];
  # How a model request shares the server and this host's memory.
  shareArgs = [
    "--share"
    "free-slot"
    "--min-free-memory"
    (toString cfg.minFreeMemoryGiB)
  ]
  ++ lib.optionals (cfg.waitForRendersAt != null) [
    "--wait-for-renders"
    cfg.waitForRendersAt
  ];

  source = "${user}@${configVars.networking.subnets.${cfg.sourceHost}.ip}";

  # Beside stateDir/flagged.jsonl (JSON Lines, so no comments in it).
  flaggedReadme = pkgs.writeText "cbz-summary-batch-flagged.README" ''
    flagged.jsonl: every book the content check has flagged,
    one JSON object a line ({"date", "path", "reason"}), oldest first. Lines are
    only added. `sudo cbz-summary-batch-status` lists the books flagged now.

    In write mode a flagged book keeps its generated summary and gets Flagged.
    Its sidecars are retained in the mirror and, when sidecars = "write", in
    the library. In report mode the book itself is not written back.

    Review the summary in ComicInfo.xml or .screenplay/BOOK.md, alongside the
    reason in flagged.jsonl. Existing flagged books may lack a summary or tag;
    requeue them to generate those with the current code:

      sudo cbz-summary-batch-ctl --requeue 'PATH' ['PATH' ...]

    Stop both stages before requeuing. A clean recheck removes Flagged in write
    mode; a later flagged result keeps it. The batch never deletes books.
  '';

  configFile = (pkgs.formats.toml { }).generate "cbz-summary-batch.toml" {
    source = {
      ssh = source;
      identity = config.sops.secrets.${keySecret}.path;
      lock_dir = cfg.lockDir;
      inherit (cfg) roots;
    };
    batch = {
      state_dir = cfg.stateDir;
      inherit (cfg) mode limit sidecars;
      min_free_memory_gib = cfg.minFreeMemoryGiB;
      min_free_gpu_gib = cfg.minFreeGpuGiB;
      rediscover_hours = 24;
      max_ahead = cfg.magivMaxAhead;
    };
    tools = {
      build_cbz_summary = lib.getExe pkgs.build-cbz-summary;
      series_cast = cfg.seriesCast;
      second_pass = cfg.seriesCast && cfg.seriesCastSecondPass;
      second_pass_args = keyArgs ++ shareArgs;
      inherit (cfg) refresh;
      # Only noted in the sidecars: a new commit in one makes nothing out of date.
      inputs = {
        nix-secrets = inputs.nix-secrets.rev or "unknown"; # the content check's question
        private-ai-sources = inputs.private-ai-sources.rev or "unknown"; # the rest
      };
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
        "--tags-min-confidence"
        cfg.tagsMinConfidence
      ]
      ++ shareArgs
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
    unitConfig = {
      StartLimitIntervalSec = 0;
      # No queue, no start (see "Needs, by hand" above).
      ConditionPathExists = "${cfg.stateDir}/state.db";
    };
    serviceConfig = {
      Type = "simple";
      User = user;
      Group = user;
      ExecStart = "${lib.getExe pkgs.cbz-summary-batch} --config ${configFile} ${args}";
      StateDirectory = lib.removePrefix "/var/lib/" cfg.stateDir;
      # Exit 75 (low memory) and failures: try again later.
      Restart = "on-failure";
      # Only the batch itself is told to stop: it ends the book's tool, lets a
      # copy to the library that has begun finish, and releases the book.
      KillMode = "mixed";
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

  # The names of the screenplay stage's further processes.
  helpers = lib.genAttrs' (lib.range 2 cfg.workers) (
    n: lib.nameValuePair "cbz-summary-batch-${toString n}" n
  );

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
        library, beside the book. "dry-run":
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
    lockDir = lib.mkOption {
      type = lib.types.strMatching "/[^[:space:]]+";
      default = "/var/lib/cbz-summary-batch-locks";
      description = "Persistent reservation directory on the library host; must match its target module.";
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
    seriesCast = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = ''
        Link characters between the chapters in one directory. The shared cast
        list is kept beside the books in .series-cast. Chapters read before this
        was on are linked too, without reading their pages again, once they have
        passed the current content check.
      '';
    };
    refresh = lib.mkOption {
      type = lib.types.listOf (
        lib.types.enum [
          "magiv"
          "pages"
          "summary"
          "check"
          "tags"
          "names"
          "rules"
        ]
      );
      default = [ ];
      description = ''
        Parts of finished books to make again when what they were made with has
        changed: the model, the wording of a question, the vocabulary, the tag
        rules, or how the program does that part. Each start compares them and
        queues only the books that are out of date, for only those parts; a
        second start queues nothing. "pages" reads every page again, which takes
        minutes for each book; the others take seconds.
      '';
    };
    seriesCastSecondPass = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = ''
        With seriesCast: when a directory's last queued book is read, ask the
        text model what each person is called (names, nicknames, pet names,
        titles) and by whom, and look again for the people still without a
        name, now that the whole cast is known. A name needs a line of its own
        chapter that uses it; pet names and titles never link anyone.
      '';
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
    waitForRendersAt = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "http://<model host>:8188";
      description = ''
        A ComfyUI on the model host's GPU: the screenplay stage sends the model
        nothing while it renders. One that can't be reached isn't waited for.
      '';
    };
    magiThreads = lib.mkOption {
      type = lib.types.ints.positive;
      default = 8;
      description = "CPU threads for Magiv3.";
    };
    workers = lib.mkOption {
      type = lib.types.ints.positive;
      default = 1;
      description = ''
        Books the screenplay stage reads at once, each in a process of its own
        and from different folders. Worth it when the model server answers
        several requests together faster than one after the other; leave it
        room for its other users.
      '';
    };
    magivMaxAhead = lib.mkOption {
      type = lib.types.ints.unsigned;
      default = 0;
      description = ''
        End the Magiv3 stage once this many books wait for the screenplay stage,
        to leave the GPU to others; its daily timer (mode "write") starts it
        again. More than the screenplay stage reads in a day, so that it never
        runs out. 0: no limit.
      '';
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

    # `sudo cbz-summary-batch-status`: each stage's queue by status, and every
    # flagged or failed book with the reason. `sudo cbz-summary-batch-ctl ARGS`
    # runs the batch as its user with this config (--sync, --move-root, ...).
    environment.systemPackages = [
      (pkgs.writeShellApplication {
        name = "cbz-summary-batch-status";
        text = ''
          # --status would create an empty queue, and the stages start once there is one.
          if [ ! -e ${cfg.stateDir}/state.db ]; then
            echo "no queue at ${cfg.stateDir}/state.db, so the stages don't start (see cbz-summary-batch.nix's header)" >&2
            exit 1
          fi
          ${lib.getExe pkgs.cbz-summary-batch} --config ${configFile} --status
          echo "how to review a flagged book or requeue it: ${cfg.stateDir}/flagged.README"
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

    systemd.services = {
      cbz-summary-batch-magiv = stage "build-cbz-summary over the CBZ library: Magiv3" "--stage magiv";
      cbz-summary-batch = lib.mkMerge [
        (stage "build-cbz-summary over the CBZ library: screenplays" "--stage screenplay")
        { wants = map (name: "${name}.service") (lib.attrNames helpers); }
      ];
    }
    // lib.mapAttrs (
      _: n:
      lib.mkMerge [
        (stage "build-cbz-summary over the CBZ library: screenplays, process ${toString n}" "--stage screenplay --worker ${toString n}")
        { partOf = [ "cbz-summary-batch.service" ]; }
      ]
    ) helpers;
    systemd.timers.cbz-summary-batch-magiv = timer;
    systemd.timers.cbz-summary-batch = timer;
  };
}
