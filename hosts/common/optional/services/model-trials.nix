###############################################################################
#
#  model-trials - try out candidate models on this host, on request
#
#  An agent (or a person) in `requesters` writes a small JSON file to
#  ROOT/requests (format: pkgs/model-trial/model_trial.py). Then:
#
#   - model-trial-fetch, started by that file, checks it and downloads the
#     model into ROOT/models: data files only, at an exact commit, checksums
#     compared, within `maxModelGiB` and `minFreeGiB`. These are not Lemonade's
#     models: nothing is registered, and model-trial-expire deletes them after
#     `keepDays`.
#   - model-trials, nightly at `startAt`, runs the oldest queued one, one a
#     night: waits up to `waitMinutes` for `readyCheck` (work that must not be
#     interrupted), stops `exclusiveUnits`, then serves the model with a
#     Lemonade of its own (this host's build, engines and recipe format) and
#     measures its speed and how often a throwaway Hermes solves a few small
#     tasks with it (pkgs/model-trial/tasks), for `runMinutes` at most. With a
#     LoRA, such as one trained for the Hermes harness, it measures with and
#     without. Results: ROOT/results/NAME/<time>/result.json.
#
#  Why the GPU must be free: two engines and a ROCm job generating at once hung
#  bill's GPU (2026-12-28), and speeds measured beside other work mean nothing.
#
#  The Hermes in a trial is not the homelab's: each task gets an empty home, the
#  trial model only, and this unit's sandbox - its own user, no network but its
#  own loopback, no secrets, no home directories. It can't reach the real
#  Hermes, its board or its memory.
#
#  Putting things back is systemd's job, not an agent's: `ExecStopPost` starts
#  whatever was stopped, however the trial ended (done, failed, out of time,
#  killed). The units stay enabled, so a reboot brings them back too. A trial
#  leaves the queue when it starts, so one that takes the host down is not
#  tried again. If one of the units comes back during a trial (a deploy), the
#  trial ends itself and is queued once more.
#
#  The agent in a trial has a shell, so the trial may write only what it must:
#  the queue, the status files and the results (finished ones are made
#  read-only). It can't touch the requests or the downloaded models.
#
#  By hand: `systemctl start model-trials` (stops the units now), `systemctl
#  stop model-trials` (puts them back).
#
###############################################################################
{
  config,
  inputs,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.model-trials;
  user = "model-trials";
  systemctl = "${config.systemd.package}/bin/systemctl";
  tool = lib.getExe pkgs.model-trial;
  inherit (config.hardware.amd-npu) lemonade;
  lemond = config.systemd.services.lemond; # the unit nix-amd-ai defines
  units = map (u: "${u}.service") cfg.exclusiveUnits;

  # The public tasks, plus `extraTasks`. One folder, so `versions.suite` names both.
  tasks =
    if cfg.extraTasks == null then
      pkgs.model-trial.tasks
    else
      pkgs.runCommand "model-trial-tasks" { } ''
        cp -r ${pkgs.model-trial.tasks} $out
        chmod u+w $out
        for task in ${cfg.extraTasks}/*/; do
          name=$(basename "$task")
          [ ! -e "$out/$name" ] || { echo "extraTasks: there is already a task $name"; exit 1; }
          for part in prompt.md check.sh files; do
            [ -e "$task/$part" ] || { echo "extraTasks: $name has no $part"; exit 1; }
          done
          cp -r "$task" "$out/$name"
        done
      '';

  configFile = pkgs.writeText "model-trials.json" (
    builtins.toJSON {
      inherit (cfg) root;
      host = config.networking.hostName;
      hub = "https://huggingface.co";
      lemond = lib.head (lib.splitString " " lemond.serviceConfig.ExecStart);
      lemonade_settings = lemond.environment.LEMONADE_DEFAULTS_PATH;
      hf_hub = "${lemond.environment.HF_HOME}/hub";
      engines = [ "llamacpp" ] ++ lib.optional (lemonade.settings ? gufo) "gufo";
      # What the host's Lemonade serves, for measuring the model in use.
      recipes = lib.mapAttrs (
        name: model:
        model
        // {
          recipe_options =
            (model.recipe_options or { })
            // lib.filterAttrs (_: v: v != null) (lemonade.recipeOptions."user.${name}" or { });
        }
      ) lemonade.customModels;
      max_model_gib = cfg.maxModelGiB;
      min_free_gib = cfg.minFreeGiB;
      keep_days = cfg.keepDays;
      run_minutes = cfg.runMinutes;
      reserve_gib = cfg.reserveMemoryGiB;
      floor_gib = cfg.floorMemoryGiB;
      exclusive_units = units;
      cgroups = "/sys/fs/cgroup/system.slice";
      tasks = "${tasks}";
      # Results compare only when all of these are the same.
      versions = {
        lemonade = lib.head (lib.splitString " " lemond.serviceConfig.ExecStart);
        settings = lemond.environment.LEMONADE_DEFAULTS_PATH;
        hermes = "${cfg.hermesPackage}";
        suite = "${tasks}";
      };
      speed_runs = 3;
      speed_lines = 400; # about 8K tokens
      task_runs = 3;
      task_minutes = 8;
    }
  );

  # Root's part before a trial: is there one, may it start, and make room.
  # Exit 1 means "not tonight", which systemd counts as skipped, not failed.
  # `stopped` lists what to start again, written before anything stops. It
  # exists from the first `readyCheck` on, so `afterwards` also runs when the
  # wait was in vain, and it keeps a unit an earlier night could not start.
  stopped = "/run/model-trials-stopped";
  takeOver = pkgs.writeShellApplication {
    name = "model-trials-take-over";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.gnugrep
    ];
    text = ''
      ${tool} --config ${configFile} pending || { echo "no trial is queued"; exit 1; }
      ready() {
        ${lib.getExe readyCheck}
      }
      touch ${stopped}
      deadline=$((SECONDS + ${toString (cfg.waitMinutes * 60)}))
      until ready; do
        if [ "$SECONDS" -ge "$deadline" ]; then
          echo "still busy after ${toString cfg.waitMinutes} minutes; the trial stays queued"
          exit 1
        fi
        sleep 30
      done
      for unit in ${lib.escapeShellArgs units}; do
        if ${systemctl} is-active --quiet "$unit" && ! grep -qxF "$unit" ${stopped}; then
          echo "$unit" >>${stopped}
        fi
      done
      while read -r unit; do
        echo "stopping $unit for the trial"
        ${systemctl} stop "$unit" || exit 1
      done <${stopped}
    '';
  };
  readyCheck = pkgs.writeShellApplication {
    name = "model-trials-ready";
    runtimeInputs = [
      pkgs.curl
      pkgs.jq
    ];
    text = cfg.readyCheck;
  };
  putBack = pkgs.writeShellApplication {
    name = "model-trials-put-back";
    runtimeInputs = [ pkgs.coreutils ];
    text = ''
      [ -e ${stopped} ] || exit 0
      failed=0
      while read -r unit; do
        started=false
        for _ in 1 2 3; do
          if ${systemctl} start "$unit"; then
            started=true
            break
          fi
          sleep 10
        done
        if $started; then
          echo "$unit is back"
        else
          echo "could not start $unit again" >&2
          failed=1
        fi
      done <${stopped}
      ${cfg.afterwards}
      [ "$failed" -eq 0 ] && rm -f ${stopped}
      exit "$failed"
    '';
  };

  sandbox = {
    User = user;
    Group = user;
    UMask = "0027";
    NoNewPrivileges = true;
    ProtectSystem = "strict";
    ProtectHome = true;
    PrivateTmp = true;
    ProtectKernelTunables = true;
    ProtectKernelModules = true;
    ProtectKernelLogs = true;
    ProtectControlGroups = true;
    ProtectClock = true;
    RestrictSUIDSGID = true;
    LockPersonality = true;
    CapabilityBoundingSet = "";
    InaccessiblePaths = [
      "-/run/secrets"
      "-/run/secrets.d"
    ];
  };
  # Run as root and outside the sandbox. "+" alone stays in the unit's private
  # network, where `readyCheck` could ask none of the host's services anything.
  onHost =
    script: "+${lib.getExe' pkgs.util-linux "nsenter"} --net=/proc/1/ns/net ${lib.getExe script}";
  # Each unit writes only its own part of `root`.
  writes = dirs: { ReadWritePaths = map (d: "${cfg.root}/${d}") dirs; };
in
{
  options.services.model-trials = {
    enable = lib.mkEnableOption "model trials on request" // {
      default = true;
    };
    root = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/ai-models/trials";
      description = "Requests, downloaded candidates and results. Keep it on a persisted disk with room.";
    };
    requesters = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Users who may request trials and read results (added to the ${user} group).";
    };
    exclusiveUnits = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "lemond" ];
      description = "Services (without .service) that use the GPU: stopped for a trial if they run, and started again after it.";
    };
    readyCheck = lib.mkOption {
      type = lib.types.lines;
      default = "true";
      description = "Shell script that succeeds when a trial may stop `exclusiveUnits`. Runs as root, with curl and jq.";
    };
    afterwards = lib.mkOption {
      type = lib.types.lines;
      default = "";
      description = "Shell commands run as root once `readyCheck` has run, whether or not a trial followed, after `exclusiveUnits` are back. For undoing what `readyCheck` did.";
    };
    startAt = lib.mkOption {
      type = lib.types.str;
      default = "01:00";
      description = "When the nightly trial may start (systemd calendar time).";
    };
    waitMinutes = lib.mkOption {
      type = lib.types.ints.positive;
      default = 60;
      description = "How long to wait for `readyCheck` before leaving the trial for the next night.";
    };
    runMinutes = lib.mkOption {
      type = lib.types.ints.positive;
      default = 90;
      description = "Longest a trial may take; the services are back at most a few minutes later.";
    };
    maxModelGiB = lib.mkOption {
      type = lib.types.ints.positive;
      description = "Largest download a request may ask for.";
    };
    minFreeGiB = lib.mkOption {
      type = lib.types.ints.positive;
      default = 300;
      description = "Disk space every download must leave free.";
    };
    reserveMemoryGiB = lib.mkOption {
      type = lib.types.ints.positive;
      default = 14;
      description = "Memory that must be available beyond the model's size, for its context and the host.";
    };
    floorMemoryGiB = lib.mkOption {
      type = lib.types.ints.positive;
      default = 6;
      description = "A trial ends when less memory than this is left.";
    };
    keepDays = lib.mkOption {
      type = lib.types.ints.positive;
      default = 14;
      description = "Delete a candidate's files after this many days. Results stay.";
    };
    extraTasks = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      example = lib.literalExpression ''"''${inputs.some-private-input}/model-trial-tasks"'';
      description = "Folder of more tasks, laid out like pkgs/model-trial/tasks, for ones that don't belong in this public repo. Each adds `task_runs` (3) runs per arm.";
    };
    hermesPackage = lib.mkOption {
      type = lib.types.package;
      default = inputs.hermes-agent.packages.${pkgs.stdenv.hostPlatform.system}.default;
      defaultText = lib.literalExpression "inputs.hermes-agent's default package";
      description = "The Hermes that does the tasks: the homelab's version, never its state.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.extraTasks == null || builtins.pathExists cfg.extraTasks;
        message = "services.model-trials.extraTasks: ${toString cfg.extraTasks} does not exist";
      }
    ];

    users.groups.${user}.members = cfg.requesters;
    users.users.${user} = {
      isSystemUser = true;
      group = user;
      extraGroups = [
        "render"
        "video"
      ];
    };

    systemd.tmpfiles.rules = [
      "d ${cfg.root} 0750 ${user} ${user} - -"
      "d ${cfg.root}/requests 2770 ${user} ${user} - -"
    ]
    ++ map (d: "d ${cfg.root}/${d} 0750 ${user} ${user} - -") [
      "queue"
      "models"
      "status"
      "results"
    ];

    systemd.paths.model-trial-fetch = {
      description = "Watch for model trial requests";
      wantedBy = [ "multi-user.target" ];
      pathConfig.PathExistsGlob = "${cfg.root}/requests/*.json";
    };
    systemd.services.model-trial-fetch = {
      description = "Check and download requested model trials";
      wants = [ "network-online.target" ];
      after = [ "network-online.target" ];
      path = [ pkgs.python3Packages.huggingface-hub ];
      environment = {
        HF_HOME = "/tmp/hf";
        HF_HUB_DOWNLOAD_TIMEOUT = "300";
        HF_HUB_DISABLE_UPDATE_CHECK = "1";
      };
      serviceConfig =
        sandbox
        // writes [
          "requests"
          "queue"
          "status"
          "models"
        ]
        // {
          Type = "oneshot";
          ExecStart = "${tool} --config ${configFile} fetch";
          TimeoutStartSec = "6h";
          PrivateDevices = true;
          # Behind everything else that uses the disk and the line.
          Nice = 19;
          IOSchedulingClass = "idle";
        };
    };

    systemd.services.model-trial-expire = {
      description = "Delete old model trial files";
      startAt = "daily";
      serviceConfig =
        sandbox
        // writes [ "models" ]
        // {
          Type = "oneshot";
          ExecStart = "${tool} --config ${configFile} expire";
          PrivateDevices = true;
          PrivateNetwork = true;
        };
    };

    systemd.timers.model-trials = {
      description = "Nightly model trial";
      wantedBy = [ "timers.target" ];
      # Not persistent: a missed night must not start one in the daytime.
      timerConfig.OnCalendar = cfg.startAt;
    };
    systemd.services.model-trials = {
      description = "Run one queued model trial with the GPU to itself";
      # A deploy leaves a running trial alone.
      restartIfChanged = false;
      path = [
        cfg.hermesPackage
        pkgs.bash
        pkgs.git
        pkgs.jq
        pkgs.python3
      ];
      # What the host's own Lemonade gets, less its paths and its LAN side.
      environment =
        removeAttrs lemond.environment [
          "HF_HOME"
          "LEMONADE_ALLOWED_ORIGINS"
          "LEMONADE_CACHE_DIR"
          "PATH"
        ]
        // {
          HOME = "/tmp";
        };
      serviceConfig =
        sandbox
        // writes [
          "queue"
          "status"
          "results"
        ]
        // {
          InaccessiblePaths = sandbox.InaccessiblePaths ++ [ "${cfg.root}/requests" ];
          Type = "exec";
          ExecCondition = onHost takeOver;
          ExecStart = "${tool} --config ${configFile} run";
          ExecStopPost = onHost putBack;
          TimeoutStartSec = "${toString (cfg.waitMinutes + 15)}min";
          RuntimeMaxSec = "${toString (cfg.runMinutes + 5)}min";
          TimeoutStopSec = "10min";
          # Its own loopback and nothing else, so the trial's server is
          # unreachable from outside and the agent can't reach anything.
          PrivateNetwork = true;
          DevicePolicy = "closed";
          # Vulkan, and ROCm for Gufo.
          DeviceAllow = [
            "char-drm rw"
            "char-kfd rw"
          ];
          inherit (lemond.serviceConfig) LimitMEMLOCK;
        };
    };

    services.systemd-failure-alert.additional-services = [
      "model-trials"
      "model-trial-fetch"
    ];
  };
}
