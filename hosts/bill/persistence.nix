{
  inputs,
  config,
  configVars,
  lib,
  pkgs,
  ...
}:
{
  imports = [ inputs.impermanence.nixosModules.impermanence ];

  fileSystems."/nix".neededForBoot = true;

  # Do not delete existing Home Manager files when enabling persistence.
  home-manager.backupCommand = lib.mkForce null;

  # systemd-pcrlock saves its policy by writing a temp file and renaming it over
  # the old one. A rename onto a bind-mounted *file* fails with EBUSY, so the
  # policy in the TPM moved on while the persisted copy stayed stale. Keep the
  # policy inside a persisted *directory* instead, where rename works.
  boot.lanzaboote.measuredBoot.pcrlockPolicy = "/var/lib/pcrlock-policy/pcrlock.json";

  assertions = [
    {
      assertion =
        config.fileSystems."/".fsType == "btrfs"
        && builtins.elem "subvol=root" config.fileSystems."/".options;
      message = "Bill's root rollback requires the Btrfs root subvolume.";
    }
  ];

  boot.initrd.systemd.services.rollback-root = {
    description = "Restore Bill's root from the blank snapshot";
    wantedBy = [ "initrd.target" ];
    requiredBy = [ "sysroot.mount" ];
    after = [ "systemd-cryptsetup@cryptroot.service" ];
    before = [ "sysroot.mount" ];
    unitConfig.DefaultDependencies = "no";
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    path = [
      pkgs.btrfs-progs
      pkgs.coreutils
      pkgs.findutils
      pkgs.gnugrep
      pkgs.util-linux
    ];
    script = ''
      set -euo pipefail

      pool=/run/bill-root-rollback
      mkdir -p "$pool"
      mount -o subvolid=5 /dev/mapper/cryptroot "$pool"
      trap 'umount "$pool"; rmdir "$pool"' EXIT

      btrfs subvolume show "$pool/root-blank" > /dev/null
      btrfs property get -ts "$pool/root-blank" ro | grep -Fx 'ro=true'
      entries=$(find "$pool/root-blank" -mindepth 1 -maxdepth 1 -print -quit)
      if [ -n "$entries" ]; then
        echo "root-blank is not empty; refusing rollback" >&2
        exit 1
      fi

      if [ -e "$pool/root-pending" ]; then
        if [ ! -e "$pool/root" ] && [ -e "$pool/root-initial" ]; then
          btrfs subvolume show "$pool/root-pending" > /dev/null
          mv "$pool/root-pending" "$pool/root"
          sync -f "$pool"
          exit 0
        fi
        echo "root-pending already exists; manual recovery required" >&2
        exit 1
      fi

      btrfs subvolume show "$pool/root" > /dev/null
      btrfs subvolume snapshot "$pool/root-blank" "$pool/root-pending"
      if [ -e "$pool/root-initial" ]; then
        btrfs subvolume show "$pool/root-initial" > /dev/null
        btrfs subvolume delete --recursive --commit-after "$pool/root"
      else
        mv "$pool/root" "$pool/root-initial"
      fi
      mv "$pool/root-pending" "$pool/root"
      sync -f "$pool"
    '';
  };

  environment.persistence."${configVars.persistFolder}" = {
    enable = true;
    hideMounts = true;
    directories = [
      {
        directory = "/etc/NetworkManager/system-connections";
        mode = "0700";
      }
      {
        directory = "/var/db/sudo/lectured";
        mode = "0700";
      }
      {
        directory = "/var/lib/beszel-agent";
        user = "beszel-agent";
        group = "beszel-agent";
        mode = "0700";
      }
      {
        directory = "/var/lib/bluetooth";
        mode = "0700";
      }
      "/var/lib/chrony"
      "/var/lib/comin"
      {
        directory = "/var/lib/comfyui-rocm";
        user = "comfyui-rocm";
        group = "comfyui-rocm";
        mode = "0750";
      }
      {
        directory = "/var/lib/fail2ban";
        mode = "0750";
      }
      "/var/lib/fwupd"
      "/var/lib/sbctl"
      "/var/lib/auto-cryptenroll"
      "/var/lib/pcrlock.d"
      "/var/lib/pcrlock-policy"
      "/var/lib/NetworkManager"
      "/var/lib/nixos"
      "/var/lib/nixpkgs-downgrade-guard"
      "/var/lib/stable-diffusion"
      "/var/lib/systemd"
    ]
    # cbz-summary-batch: queue, sidecar mirror, work folders, reports, JSON for search
    ++ lib.optional config.services.cbz-summary-batch.enable {
      directory = "/var/lib/cbz-summary-batch";
      user = "cbz-summary-batch";
      group = "cbz-summary-batch";
      mode = "0750";
    };
    files = [
      "/etc/machine-id"
      {
        file = "/etc/ssh/ssh_host_ed25519_key";
        parentDirectory.mode = "0755";
      }
      {
        file = "/etc/ssh/ssh_host_ed25519_key.pub";
        parentDirectory.mode = "0755";
      }
      {
        file = "/etc/ssh/ssh_host_rsa_key";
        parentDirectory.mode = "0755";
      }
      {
        file = "/etc/ssh/ssh_host_rsa_key.pub";
        parentDirectory.mode = "0755";
      }
      {
        file = "/etc/ssh/ssh_host_mldsa44_ed25519_key";
        parentDirectory.mode = "0755";
      }
      {
        file = "/etc/ssh/ssh_host_mldsa44_ed25519_key.pub";
        parentDirectory.mode = "0755";
      }
    ];
  };
}
