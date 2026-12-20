# Lets a running video encode use more memory while ComfyUI is idle.
#
# The transcoder units carry fixed MemoryHigh/MemoryMax caps so an encode can
# never fill memory beside ComfyUI. Some 8K sources need more (2026-12-19: one
# was OOM-killed at 29 GiB). This service watches ComfyUI's queue: after it
# has been empty for `idleSeconds` while an encode runs, it asks ComfyUI to
# unload its models and raises the units' caps to what is actually free (less
# `reserveGiB`, at most `ceilingGiB`). When ComfyUI gets work, the caps drop
# back to the units' own values within a few seconds; an encode above them is
# then killed and retried later (it counts as one of the file's attempts).
# See transcode-memory-boost.sh.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.transcode-memory-boost;
  transcoder = config.services.nzbget-to-management or { };
  orDefault = value: fallback: if value != null then value else fallback;
  boost = pkgs.writeShellApplication {
    name = "transcode-memory-boost";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.curl
      pkgs.gawk
      pkgs.jq
      config.systemd.package
    ];
    text = builtins.readFile ./transcode-memory-boost.sh;
  };
in
{
  options.services.transcode-memory-boost = {
    enable = lib.mkEnableOption "raising the transcoders' memory caps while ComfyUI is idle";
    units = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [
        "nzbget-to-management"
        "stash-video-convert"
      ];
      description = "Transcoder units whose caps are raised and restored.";
    };
    baseHigh = lib.mkOption {
      type = lib.types.str;
      default = orDefault (transcoder.memoryHigh or null) "28G";
      defaultText = lib.literalExpression "config.services.nzbget-to-management.memoryHigh";
      description = "MemoryHigh to restore when ComfyUI is busy (the units' own value).";
    };
    baseMax = lib.mkOption {
      type = lib.types.str;
      default = orDefault (transcoder.memoryMax or null) "29G";
      defaultText = lib.literalExpression "config.services.nzbget-to-management.memoryMax";
      description = "MemoryMax to restore when ComfyUI is busy (the units' own value), in whole GiB (e.g. 29G).";
    };
    comfyuiUrl = lib.mkOption {
      type = lib.types.str;
      default = "http://127.0.0.1:8188";
      description = "ComfyUI's API (its /queue and /free endpoints).";
    };
    idleSeconds = lib.mkOption {
      type = lib.types.ints.positive;
      default = 120;
      description = "How long ComfyUI's queue must be empty before its models are unloaded and the caps raised.";
    };
    reserveGiB = lib.mkOption {
      type = lib.types.ints.positive;
      default = 6;
      description = "Memory left free for the rest of the system when raising.";
    };
    ceilingGiB = lib.mkOption {
      type = lib.types.ints.positive;
      default = 48;
      description = "Highest MemoryMax the caps are raised to.";
    };
  };

  config = lib.mkIf cfg.enable {
    systemd.services.transcode-memory-boost = {
      description = "Raise the transcoders' memory caps while ComfyUI is idle";
      wantedBy = [ "multi-user.target" ];
      environment = {
        UNITS = lib.concatStringsSep " " cfg.units;
        BASE_HIGH = cfg.baseHigh;
        BASE_MAX = cfg.baseMax;
        COMFYUI_URL = cfg.comfyuiUrl;
        IDLE_SECONDS = toString cfg.idleSeconds;
        RESERVE_GIB = toString cfg.reserveGiB;
        CEILING_GIB = toString cfg.ceilingGiB;
        STATE_DIR = "/run/transcode-memory-boost";
      };
      serviceConfig = {
        # systemctl set-property on other units needs root.
        ExecStart = lib.getExe boost;
        ExecStopPost = "${lib.getExe boost} --restore";
        RuntimeDirectory = "transcode-memory-boost";
        RuntimeDirectoryPreserve = true;
        Restart = "always";
        RestartSec = "10s";
      };
    };
  };
}
