# Recovers a USB (xHCI) host controller that dies during boot.
#
# Some controllers lock up while a device is first set up (for example a
# bus-powered drive enclosure that browns out); the kernel then logs
# "<pci address>: HC died" and every port on that controller stays dead until
# the controller is reset. This service watches for that during boot and, when
# it happens (or when the expected devices never appear), unbinds and rebinds
# the controller's driver, which resets it. Whenever the devices do turn up,
# even minutes late, it re-runs the mounts and the services that were waiting
# on them, whose own device waits will usually have expired by then.
#
# It runs beside the rest of boot (it never delays it) and does nothing when
# the devices appear on their own.
{
  config,
  lib,
  pkgs,
  ...
}:

with lib;

let
  cfg = config.services.xhci-recovery;

  script = pkgs.writeShellApplication {
    name = "xhci-recovery";
    runtimeInputs = with pkgs; [
      coreutils
      gnugrep
      util-linux
      systemd
    ];
    text = ''
      controllers=(${escapeShellArgs cfg.controllers})
      devices=(${escapeShellArgs cfg.devices})
      timeout=${toString cfg.timeout}

      all_present() {
        local d
        for d in "''${devices[@]}"; do
          [[ -e $d ]] || return 1
        done
      }

      # Controllers the kernel has declared dead since boot.
      dead_controllers() {
        local c
        for c in "''${controllers[@]}"; do
          if dmesg | grep -qF "$c: HC died"; then
            echo "$c"
          fi
        done
      }

      reset_controller() {
        local c="$1"
        echo "resetting USB controller $c"
        echo "$c" >/sys/bus/pci/drivers/xhci_hcd/unbind || true
        sleep 2
        echo "$c" >/sys/bus/pci/drivers/xhci_hcd/bind
      }

      reset=()
      for ((i = 0; i < timeout; i++)); do
        if all_present; then
          echo "all devices present; nothing to do"
          exit 0
        fi
        mapfile -t dead < <(dead_controllers)
        if [[ ''${#dead[@]} -gt 0 ]]; then
          echo "kernel reports dead USB controller(s): ''${dead[*]}"
          for c in "''${dead[@]}"; do
            reset_controller "$c"
          done
          reset=("''${dead[@]}")
          break
        fi
        sleep 1
      done

      if [[ ''${#reset[@]} -eq 0 ]]; then
        if all_present; then
          echo "all devices present; nothing to do"
          exit 0
        fi
        # No crash was logged but the devices never showed up: the controller
        # may have hung without the kernel noticing. Reset each one once.
        echo "devices still missing after ''${timeout}s: ''${devices[*]}"
        for c in "''${controllers[@]}"; do
          reset_controller "$c"
        done
      fi

      # Wait for the devices to come back, however late (a device that keeps
      # failing to set up can take minutes, or be replugged by hand).
      for ((i = 0; i < ${toString cfg.lateTimeout}; i++)); do
        if all_present; then
          echo "devices present after ''${timeout}+''${i}s; starting the mounts and services waiting on them"
          # By now the mounts' own device waits have usually run out; this
          # retries them and pulls in the services that needed them. Both are
          # no-ops for anything already running.
          systemctl start --no-block local-fs.target multi-user.target
          exit 0
        fi
        sleep 1
      done
      echo "devices still missing: ''${devices[*]}" >&2
      exit 1
    '';
  };
in
{
  options.services.xhci-recovery = {
    enable = mkEnableOption "resetting USB host controllers that die during boot";

    controllers = mkOption {
      type = types.listOf types.str;
      example = [ "0000:05:00.0" ];
      description = ''
        PCI addresses of the xHCI controllers to watch (see `lspci -D | grep USB`).
      '';
    };

    devices = mkOption {
      type = types.listOf types.str;
      example = [ "/dev/disk/by-label/external" ];
      description = ''
        Device paths expected on those controllers. While all of them exist
        nothing is reset; if any is still missing after `timeout` seconds the
        controllers are reset once even without a logged crash.
      '';
    };

    timeout = mkOption {
      type = types.ints.positive;
      default = 60;
      description = "Seconds to wait for the devices before resetting anyway.";
    };

    lateTimeout = mkOption {
      type = types.ints.positive;
      default = 600;
      description = ''
        Seconds to keep waiting after a reset (or after `timeout` passed) for
        the devices to appear. Whenever they do, the mounts and services that
        need them are started, since their own device waits (90s by default)
        have usually expired by then.
      '';
    };
  };

  config = mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.controllers != [ ] && cfg.devices != [ ];
        message = "services.xhci-recovery needs at least one controller and one device.";
      }
    ];

    systemd.services.xhci-recovery = {
      description = "Reset USB controllers that die during boot";
      wantedBy = [ "sysinit.target" ];
      after = [ "systemd-udevd.service" ];
      unitConfig.DefaultDependencies = false;
      # Runs beside the rest of boot instead of holding it up.
      serviceConfig = {
        Type = "exec";
        ExecStart = getExe script;
      };
      restartIfChanged = false;
    };
  };
}
