{
  config,
  lib,
  pkgs,
  ...
}:

with lib;
with lib.attrsets;
with lib.lists;
with lib.options;
with lib.types;

let
  cfg = config.services.nzbget-to-management;

  daemonScript = pkgs.writeShellApplication {
    name = "transcodeVideoFiles.sh";
    runtimeInputs = with pkgs; [
      findutils
      coreutils
      util-linux
      handbrake
      inotify-tools
      # The memory floor reads MemAvailable with awk. Without it on PATH the
      # read fails closed as 0 GiB and the daemon never starts an encode.
      gawk
    ];
    text = builtins.readFile ./nzbget-to-management.sh;
  };
in
{
  options.services.nzbget-to-management = {
    enable = mkEnableOption "Video Sync from Sauron Windows PC";

    downloadedDestDir = mkOption {
      description = "Path to directory where to-be-transcoded videos are placed by downloader.";
      type = str;
    };

    unpackingDirName = mkOption {
      description = "Name of unpacking directory downloader uses for unpacking partial files.";
      type = str;
      default = "_unpack";
    };

    transcodingTempDir = mkOption {
      description = "Path to directory where transcoded videos are placed while being transcoded.";
      type = str;
    };

    finishedVideoDir = mkOption {
      description = "Path to directory where fully-transcoded videos are placed.";
      type = str;
    };

    handbrakePresetJsonFilePath = mkOption {
      description = "Path to Handbrake preset export file with preset to be used.";
      type = str;
    };

    handbrakePreset = mkOption {
      description = "Handbrake preset to be used.";
      type = str;
    };

    memoryHigh = mkOption {
      type = nullOr str;
      default = null;
      description = ''
        MemoryHigh applied to the transcode daemon unit. The kernel starts
        reclaiming memory aggressively past this point; combined with the
        hard cap below this is the cheapest way to make the unit the
        sacrificial crasher instead of anything else on the host. Null keeps
        the unit unlimited (the pre-2026-12-18 behaviour).
      '';
    };

    memoryMax = mkOption {
      type = nullOr str;
      default = null;
      description = ''
        MemoryMax applied to the transcode daemon unit. Excess memory kills
        the unit (the daemon retries next pass). Null keeps the unit unlimited
        (the pre-2026-12-18 behaviour).
      '';
    };

    maxInterruptions = mkOption {
      type = ints.positive;
      default = 20;
      description = ''
        How many times an encode of one file may be cut short by something
        outside the file (the OOM killer, or a full disk) before the file is
        moved aside. These do not count as failed attempts.
      '';
    };

    minAvailableMemoryGB = mkOption {
      type = nullOr ints.positive;
      default = null;
      description = ''
        Do not start an encode while the host's available memory
        (MemAvailable) is below this many GiB; wait and look again. Null
        disables the check.
      '';
    };

    minFreeDiskGB = mkOption {
      type = nullOr ints.positive;
      default = null;
      description = ''
        Do not start an encode unless the transcoding directory's filesystem
        has room for the input's size plus this many GiB; wait and look
        again. Null disables the check.
      '';
    };

    sharedLockPath = mkOption {
      type = nullOr str;
      default = null;
      description = ''
        Path to a shared flock file, created on boot with mode 0666. At most
        one transcode across all pipelines using this path runs at a time;
        files found while the lock is held are retried next pass. Null
        disables the shared lock (each pipeline serialises only against
        itself).
      '';
    };
  };

  config = mkIf cfg.enable {
    systemd.tmpfiles.rules = mkIf (cfg.sharedLockPath != null) [
      "f ${cfg.sharedLockPath} 0666 - - -"
    ];

    # The daemon logic lives in a standalone file (nzbget-to-management.sh,
    # next to this module) so the regression test can run it directly against
    # fixture directories; the unit reads config from the environment below.
    systemd.services.nzbget-to-management = {
      enable = mkDefault true;
      description = "Video Transcoder Daemon";
      after = [ "default.target" ];
      wantedBy = [ "default.target" ];

      environment = {
        INPUT_ROOT = cfg.downloadedDestDir;
        UNPACKING_DIR_NAME = cfg.unpackingDirName;
        TRANSCODE_DIR = cfg.transcodingTempDir;
        FINAL_DIR = cfg.finishedVideoDir;
        PRESET_FILE = cfg.handbrakePresetJsonFilePath;
        PRESET_NAME = cfg.handbrakePreset;
        REGISTRY_FILE = "/var/lib/nzbget-to-management/transcoded.log";
        MAX_INTERRUPTIONS = toString cfg.maxInterruptions;
      }
      // lib.optionalAttrs (cfg.minAvailableMemoryGB != null) {
        MIN_AVAILABLE_MEM_GB = toString cfg.minAvailableMemoryGB;
      }
      // lib.optionalAttrs (cfg.minFreeDiskGB != null) {
        MIN_FREE_DISK_GB = toString cfg.minFreeDiskGB;
      }
      // lib.optionalAttrs (cfg.sharedLockPath != null) {
        SHARED_LOCK_PATH = cfg.sharedLockPath;
      };

      serviceConfig = {
        StateDirectory = "nzbget-to-management";
        Restart = "on-failure";
        # Bounded exponential backoff across restarts so an OOM-killed loop
        # cannot spin the daemon in a tight cycle; per-file attempt counters
        # (persisted in the attempt state file before HandBrake launches)
        # decide which files have been given up.
        RestartSec = "30s";
        RestartSteps = 3;
        RestartMaxDelaySec = "5min";
        # Sacrificial crashers: the kernel kills this unit rather than
        # ComfyUI/sshd/Stash when memory runs short; the daemon retries next
        # pass. Null leaves the unit unlimited (pre-2026-12-18 behaviour).
        MemoryMax = cfg.memoryMax;
        MemoryHigh = cfg.memoryHigh;

        # Fix stash dir permissions before we run
        ExecStartPre = [
          "${pkgs.coreutils}/bin/chmod 755 ${config.services.stash.dataDir}"
        ];
      };

      serviceConfig.ExecStart = lib.getExe daemonScript;
    };
  };
}
