# Keeps the files of chosen Lemonade models in memory, so Gufo reads them from
# there instead of from the disk.
#
# Gufo reads a model with direct I/O: loading goes to the disk even when the
# whole file is in the page cache, and it goes back to the file to generate. On
# bill that made a load take from 20 seconds to most of an hour, as its two
# drives sometimes drop to 13 MB/s (2026-12-28). From memory it takes 5 s.
#
# At start, before lemond, each file is copied to a tmpfs and bind-mounted over
# its place in Lemonade's Hugging Face cache. lemond can restart without a new
# copy. If this fails, Lemonade still starts and reads from the disk.
#
# The copy cannot be evicted: it takes the files' size out of memory for good.
# While a file is mounted over, Lemonade cannot delete it (stop this unit first).
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.lemonade-ram-models;
  lemonade = config.hardware.amd-npu.lemonade;
  hub = "${lemonade.cacheDir}/hf/hub";
  mountDir = "/run/lemonade-ram-models";

  # A checkpoint is "owner/repo:file"; its place in the cache, any revision.
  pattern =
    checkpoint:
    let
      parts = lib.splitString ":" checkpoint;
    in
    "models--${lib.replaceStrings [ "/" ] [ "--" ] (lib.head parts)}/snapshots/*/${lib.last parts}";
  patterns = lib.unique (
    lib.concatMap (
      name: map pattern (lib.attrValues lemonade.customModels.${name}.checkpoints)
    ) cfg.models
  );

  start = pkgs.writeShellApplication {
    name = "lemonade-ram-models-start";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.gawk
      pkgs.pv
      pkgs.util-linux
    ];
    text = ''
      cd ${lib.escapeShellArg hub}
      patterns=(${lib.escapeShellArgs patterns})
      files=()
      shopt -s nullglob
      for pattern in "''${patterns[@]}"; do
        # Snapshot entries are files, or links to ../../blobs/<hash>.
        # shellcheck disable=SC2206 # the pattern is meant to expand
        matches=($pattern)
        if [ "''${#matches[@]}" -eq 0 ]; then
          echo "$pattern: not downloaded yet; it will be read from the disk"
          continue
        fi
        mapfile -t found < <(readlink -f "''${matches[@]}" | sort -u)
        files+=("''${found[@]}")
      done
      [ "''${#files[@]}" -gt 0 ] || exit 0

      need=$(stat -c %s "''${files[@]}" | awk '{ s += $1 } END { print int(s / 1048576) }')
      available=$(awk '/^MemAvailable:/ { print int($2 / 1024) }' /proc/meminfo)
      if [ "$((available - need))" -lt ${toString (cfg.keepFreeGiB * 1024)} ]; then
        echo "the copy needs $need MiB and $available MiB is available, which would leave less than ${toString cfg.keepFreeGiB} GiB; models will be read from the disk" >&2
        exit 1
      fi

      mkdir -p ${mountDir}
      mount -t tmpfs -o "mode=0755,noswap,size=$((need + 64))m" lemonade-ram-models ${mountDir}
      n=0
      for file in "''${files[@]}"; do
        copy=${mountDir}/$n
        n=$((n + 1))
        # Rate-limited: bill's drives slow down after long reads at full speed.
        pv --quiet --rate-limit ${cfg.copyRate} "$file" > "$copy"
        chown --reference="$file" "$copy"
        chmod --reference="$file" "$copy"
        # The disk copy's page cache is of no more use.
        dd if="$file" iflag=nocache count=0 status=none
        mount --bind "$copy" "$file"
        echo "in memory: $file"
      done
    '';
  };

  # Also run after a failed start. Lazy unmounts: a running Gufo keeps the
  # files it has open.
  stop = pkgs.writeShellApplication {
    name = "lemonade-ram-models-stop";
    runtimeInputs = [
      pkgs.gawk
      pkgs.util-linux
    ];
    text = ''
      findmnt --raw --noheadings --types tmpfs --output SOURCE,TARGET |
        awk '$1 ~ /^lemonade-ram-models\[/ { print $2 }' |
        while IFS= read -r target; do umount --lazy "$target"; done || true
      if findmnt ${mountDir} > /dev/null; then umount --lazy ${mountDir}; fi
    '';
  };
in
{
  options.services.lemonade-ram-models = {
    models = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "Qwen4-35B-A3B-dealignai-Q6_K-GGUF" ];
      description = "Lemonade custom models (names without `user.`) whose files are kept in memory.";
    };
    keepFreeGiB = lib.mkOption {
      type = lib.types.ints.unsigned;
      default = 64;
      description = "Copy nothing if it would leave less memory than this available.";
    };
    copyRate = lib.mkOption {
      type = lib.types.str;
      default = "1400m";
      description = "Fastest rate to read the disk at, as `pv --rate-limit` takes it (bytes per second).";
    };
  };

  config = lib.mkIf (cfg.models != [ ]) {
    systemd.services.lemonade-ram-models = {
      description = "Keep Lemonade model files in memory";
      wantedBy = [ "multi-user.target" ];
      before = [ "lemond.service" ];
      unitConfig.RequiresMountsFor = [ hub ];
      # A changed script applies at the next boot, not by recopying everything
      # under a running model.
      restartIfChanged = false;
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = lib.getExe start;
        ExecStopPost = lib.getExe stop;
        TimeoutStartSec = "2h"; # 51 GB at 13 MB/s is over an hour
      };
    };
    systemd.services.lemond = {
      wants = [ "lemonade-ram-models.service" ];
      after = [ "lemonade-ram-models.service" ];
    };
    services.systemd-failure-alert.additional-services = [ "lemonade-ram-models" ];
  };
}
