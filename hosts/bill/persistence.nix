###############################################################################
#
# System-Level Persistence (root is reset to an empty snapshot on every boot)
#
# Model weights live on their own subvolume (/var/lib/ai-models), and /home,
# /nix and /var/log are subvolumes too, so none of them are listed here.
#
###############################################################################

{
  inputs,
  configVars,
  configLib,
  lib,
  ...
}:

{
  imports = [
    inputs.impermanence.nixosModules.impermanence
    (configLib.relativeToRoot "hosts/common/optional/auto-persist-dirs.nix")
  ];

  environment.persistence."${configVars.persistFolder}" = {
    enable = lib.mkDefault true;
    hideMounts = true;
    directories = [
      "/etc/NetworkManager/system-connections"
      "/var/db/sudo/lectured"
      "/var/lib/chrony"
      "/var/lib/comin" # comin deployment state + repo checkout
      "/var/lib/fwupd" # LVFS firmware client: pending.db holds queued updates applied at reboot
      "/var/lib/nixos"
      "/var/lib/nixpkgs-downgrade-guard" # newest nixpkgs ever activated here
      "/var/lib/systemd/coredump"
    ];
    files = [
      "/etc/machine-id"
      # logrotate.status is deliberately not persisted (atomic rename fails on a
      # bind mount; see hosts/barliman/persistence.nix).
      {
        file = "/etc/ssh/ssh_host_ed25519_key";
        parentDirectory.mode = "0755";
      }
      {
        file = "/etc/ssh/ssh_host_ed25519_key.pub";
        parentDirectory.mode = "0755";
      }
    ];
  };

  # Impermanence rollback, the systemd-initrd pattern from barliman/bombadil.
  # The pool spans two drives; initrd-root-device.target is only reached once
  # udev has seen both members, so the label mounts the whole filesystem.
  boot.initrd.systemd.services.rollback-root = {
    description = "Rollback root filesystem to blank snapshot";
    wantedBy = [ "initrd.target" ];
    after = [ "initrd-root-device.target" ];
    before = [ "sysroot.mount" ];
    unitConfig.DefaultDependencies = "no";
    serviceConfig.Type = "oneshot";
    script = ''
      mkdir -p /mnt
      mount -o subvol=/ /dev/disk/by-label/bree /mnt

      # Nested subvolumes under /root (systemd-nspawn leftovers, tmp, srv) must go first.
      btrfs subvolume list -o /mnt/root |
      cut -f9 -d ' ' |
      while read subvolume; do
        echo "deleting /$subvolume subvolume..."
        btrfs subvolume delete "/mnt/$subvolume"
      done

      echo "deleting /root subvolume..."
      btrfs subvolume delete /mnt/root

      echo "restoring blank /root subvolume..."
      btrfs subvolume snapshot /mnt/root-blank /mnt/root

      umount /mnt
    '';
  };
}
