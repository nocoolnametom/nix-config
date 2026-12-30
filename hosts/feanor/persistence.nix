###############################################################################
#
# System-Level Persistence
# (User-level lives in home/<user>/persistence/feanor.nix)
#
# Root is wiped on every boot from the `root-blank` snapshot; only what is
# listed here survives. Adapted from hosts/barliman/persistence.nix, with the
# btrfs label changed to `formenos`.
#
# NOTE ON THE DOCKER PHASE:
# While stacks are still being hand-tuned through Komodo, every new bind-mount
# path a container wants must be added below (or live under /silmaril, which
# is a separate pool and is never wiped). A container that writes to an
# undeclared path on the root filesystem will silently lose its data at the
# next reboot. `enable` is lib.mkDefault so you can flip it off for a boot if
# something needs chasing down.
#
###############################################################################

{
  inputs,
  config,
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
      "/var/db/sudo/lectured"
      "/var/lib/audiobookshelf" # library DB (users, listening progress) + metadata/covers
      "/var/lib/autocaliweb" # config (app.db, acw.db) + ingest; library is in Syncthing
      "/var/lib/beszel-agent" # Beszel agent fingerprint/identity
      "/var/lib/btrfs" # scrub status/history for `btrfs scrub status`
      "/var/lib/chrony"
      "/var/lib/docker" # container images + volumes
      "/var/lib/jellyfin" # library DB, metadata, user state
      "/var/lib/kanidm" # SSO database: users, passwords, passkeys, sessions
      "/var/lib/navidrome" # music DB: users, playlists, play history
      "/var/lib/kavita" # comics reader DB, covers, progress
      "/var/lib/kavitan" # limited-access reader DB (holds the Kavita+ licence)
      "/var/lib/mitracal" # multi-user calendaring
      "/var/lib/monline" # subscription monitoring
      "/var/cache/immich" # ML models (~1 GB); re-downloaded on every boot otherwise
      "/var/lib/immich"
      "/var/lib/nfs" # NFS server state, so clients recover cleanly after reboot
      "/var/lib/comin" # comin deployment state + repo checkout
      "/var/lib/nixos"
      "/var/lib/nixpkgs-downgrade-guard" # newest nixpkgs ever activated here
      "/var/lib/postgresql" # immich + podfetch DBs - on NVMe, not the btrfs HDD pool
      "/var/lib/redis-immich" # Immich job queue
      "/var/backup/postgresql" # nightly pg_dump of podfetch (backed up by borg)
      "/var/lib/private/webdav"
      # n8n (DynamicUser): SQLite DB and execution history. Owner, credentials
      # and workflows are re-provisioned from Nix on every start anyway.
      "/var/lib/private/n8n"
      "/var/lib/samba"
      "/var/lib/syncthing" # index DB + device keys; losing this re-hashes everything
      "/var/lib/systemd/coredump"
      # Stamp files for Persistent=true timers (cirdan-sync, borg, pg dump,
      # btrfs scrub, docker prune); without them missed runs are never caught up.
      "/var/lib/systemd/timers"
      "/var/lib/redis-tubearchivist" # TubeArchivist app settings + task queue
      "/var/lib/tubearchivist" # elasticsearch index + cache (media is on the pool)

      # Komodo keeps each stack as a plain compose.yaml on disk. Persisting
      # this directory is what makes the eventual arion migration a matter of
      # reading files rather than exporting from a database.
      "/var/lib/komodo"
    ]
    ++ lib.optional config.services.cbz-summary-batch-target.enable {
      directory = config.services.cbz-summary-batch-target.lockDir;
      user = "cbz-summary-batch";
      group = config.services.cbz-summary-batch-target.lockGroup;
      mode = "2770";
    };
    files = [
      "/etc/machine-id"
      "/etc/machine-info"
      "/etc/nix/id_rsa"
      # logrotate.status is NOT bind-mounted: logrotate writes via atomic rename
      # (write temp, rename into place) which fails on a bind-mount target with
      # "Device or resource busy".  Losing it on reboot is harmless — logrotate
      # recreates it and may re-rotate a few logs once.
      # "/var/lib/logrotate.status"
      {
        file = "/etc/ssh/ssh_host_ed25519_key";
        parentDirectory = {
          mode = "0755";
        };
      }
      {
        file = "/etc/ssh/ssh_host_ed25519_key.pub";
        parentDirectory = {
          mode = "0755";
        };
      }
      {
        file = "/etc/ssh/ssh_host_rsa_key";
        parentDirectory = {
          mode = "0755";
        };
      }
      {
        file = "/etc/ssh/ssh_host_rsa_key.pub";
        parentDirectory = {
          mode = "0755";
        };
      }
    ];
  };

  # Give nixos-rebuild a /etc/nixos it can find the flake through, so a bare
  # `sudo nixos-rebuild switch` (without --flake) works.  Nix resolves
  # imports relative to the symlink *target*'s directory, so only flake.nix
  # and flake.lock need to be present here — all relative paths in flake.nix
  # resolve against the real repo directory automatically.
  # tmpfiles runs after local-fs.target, which is after the impermanence
  # user bind mounts (including ~/Projects), so the targets exist.
  systemd.tmpfiles.rules =
    let
      repo = "/home/${configVars.username}/Projects/nocoolnametom/nix-config";
    in
    [
      "d /etc/nixos 0755 root root - -"
      "L /etc/nixos/flake.nix  - - - - ${repo}/flake.nix"
      "L /etc/nixos/flake.lock - - - - ${repo}/flake.lock"
    ];

  # Restore the blank root subvolume on every boot, so that anything not
  # persisted above is genuinely gone.
  #
  # This follows hosts/bombadil/hardware-configuration.nix, NOT the older
  # boot.initrd.postResumeCommands form in hosts/barliman/persistence.nix -
  # that option is rejected outright under systemd stage 1 initrd, which every
  # host in this repo now uses. (barliman only gets away with it because its
  # persistence.nix import is commented out.)
  #
  # /root already contains nested subvolumes by this point (var/lib/machines,
  # var/lib/portables), and `btrfs subvolume delete` refuses to remove a
  # subvolume that still has children - hence the delete loop before the
  # snapshot restore.
  boot.initrd.systemd.services.rollback-root = {
    description = "Rollback root filesystem to blank snapshot";
    wantedBy = [ "initrd.target" ];
    after = [ "initrd-root-device.target" ];
    before = [ "sysroot.mount" ];
    unitConfig.DefaultDependencies = "no";
    serviceConfig.Type = "oneshot";
    script = ''
      mkdir -p /mnt
      mount -o subvol=/ /dev/disk/by-label/formenos /mnt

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
