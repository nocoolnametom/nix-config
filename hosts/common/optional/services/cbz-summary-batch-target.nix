###############################################################################
#
#  cbz-summary-batch-target - the account cbz-summary-batch logs in to
#
#  On the host holding the CBZ library. The batch service on the batch host
#  (hosts/common/optional/services/cbz-summary-batch.nix) lists books with
#  `find`, copies them and their sidecar files out with `cat` and `tar`, and
#  puts updated books and new sidecar files back (a temporary file beside
#  each, then `mv`), all over SSH as this account. Its roots must be the
#  writable library path (on feanor the Syncthing folder, not the read-only
#  bind at /var/lib/kavitan-library).
#
#  The account gets, by construction:
#   - login only with the batch key, only from the batch host's address, and
#     no forwarding of ports, agents or X11, and no pty (`restrict`);
#   - no sudo and no root-equivalent group: only `groups`, which must name
#     the library's group so it can write there (the library is in the
#     limited-access tier, so that is allowed here on purpose).
#
#  Both batch stages reserve each book in lockDir on this host. Maintenance can
#  use `cbz-book-lock --book /srv/library/Example.cbz -- command args...` from
#  normalize-cbz-tags; exit 75 means busy. Use exactly the queue's absolute path,
#  not a symlink alias. While holding the reservation, recheck the live queue:
#  the lock helper does not know which books are flagged. Also check the book's
#  current metadata. Reservations only coordinate participants in this protocol;
#  other writers must be separately coordinated.
#
#  Stopping a stage releases its book; reservations deliberately survive crashes
#  and disconnects, and hold up only the book's folder. Their owner file
#  records the book, host, PID and stage. Before removing an abandoned owner file
#  and its directory, verify the worker AND any child processes cannot still
#  write; never clear a reservation merely because it is old. Persist lockDir
#  across reboots. Deploy this target before the batch host; wait for both old
#  batch workers to finish naturally before starting coordinated maintenance.
#
###############################################################################
{
  config,
  lib,
  pkgs,
  configLib,
  configVars,
  ...
}:
let
  cfg = config.services.cbz-summary-batch-target;
  user = "cbz-summary-batch";
  keyPresent = builtins.pathExists cfg.publicKeyFile;
  key = lib.removeSuffix "\n" (builtins.readFile cfg.publicKeyFile);
  rootEquivalentGroups = [
    "wheel"
    "root"
    "docker"
    "podman"
    "libvirtd"
    "disk"
    "kvm"
    "adm"
    "shadow"
    "sudo"
    "nixbld"
    "keys"
  ];
in
{
  options.services.cbz-summary-batch-target = {
    enable = lib.mkEnableOption "the account the CBZ library batch logs in to (needs its public key first)";
    publicKeyFile = lib.mkOption {
      type = lib.types.path;
      default = configLib.relativeToRoot "hosts/common/users/${configVars.username}/cbz-summary-batch-keys/cbz-summary-batch.pub";
      defaultText = lib.literalExpression "hosts/common/users/<username>/cbz-summary-batch-keys/cbz-summary-batch.pub";
      description = "Public half of the batch service's SSH key (sops secret homelab/cbz-summary-batch/ssh-key).";
    };
    allowFrom = lib.mkOption {
      type = lib.types.nonEmptyListOf lib.types.str;
      example = lib.literalExpression "[ configVars.networking.subnets.<batch host>.ip ]";
      description = "Addresses the batch service may log in from.";
    };
    groups = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ "datadat" ];
      description = "Groups for reading and writing the library (its files' group).";
    };
    lockDir = lib.mkOption {
      type = lib.types.strMatching "/[^[:space:]]+";
      default = "/var/lib/cbz-summary-batch-locks";
      description = "Persistent per-book reservation directory; must match the batch host's lockDir.";
    };
    lockGroup = lib.mkOption {
      type = lib.types.str;
      default = "datadat";
      description = "Group shared by the batch account and people running library maintenance.";
    };
    kavitaIgnore = {
      folders = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ ];
        example = [ "/srv/library/Manga/Books" ];
        description = ''
          Kavita library folders (the folders a Kavita library scans) that get a
          .kavitaignore hiding the batch's sidecar folders (.magiv/, .screenplay/).
          Kavita skips dot folders today; this keeps them out of the library if that
          changes. The file is written at boot and on each switch.
        '';
      };
      user = lib.mkOption {
        type = lib.types.str;
        default = "root";
        description = "Owner of the .kavitaignore files (the library folders' owner).";
      };
      group = lib.mkOption {
        type = lib.types.str;
        default = "root";
        description = "Group of the .kavitaignore files (the library folders' group).";
      };
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = keyPresent;
        message = "cbz-summary-batch-target: add the batch key's public half at ${toString cfg.publicKeyFile}.";
      }
      {
        assertion = !lib.any (g: lib.elem g rootEquivalentGroups) cfg.groups;
        message = "services.cbz-summary-batch-target.groups: ${lib.concatStringsSep ", " (lib.intersectLists rootEquivalentGroups cfg.groups)} would make the account root (or able to read what root can).";
      }
      {
        assertion = lib.elem cfg.lockGroup cfg.groups;
        message = "services.cbz-summary-batch-target.lockGroup must be one of its groups.";
      }
    ];

    users.groups.${user} = { };
    users.users.${user} = {
      isSystemUser = true;
      group = user;
      extraGroups = cfg.groups;
      home = "/var/empty";
      shell = pkgs.bashInteractive;
      openssh.authorizedKeys.keys = lib.optional keyPresent ''from="${lib.concatStringsSep "," cfg.allowFrom}",restrict ${key}'';
    };

    # As in agent-target.nix: same priority as openssh.nix's mkDefault, so the
    # lists merge instead of replacing it.
    services.openssh.settings.AllowGroups = lib.mkDefault [ user ];
    services.openssh.settings.AllowUsers = map (ip: "${user}@${ip}") cfg.allowFrom;

    # "f+": written (replaced) at boot and on each switch, so its content follows this file.
    systemd.tmpfiles.rules = [
      "d ${cfg.lockDir} 2770 ${user} ${cfg.lockGroup} - -"
    ]
    ++ map (
      folder:
      "f+ '${folder}/.kavitaignore' 0660 ${cfg.kavitaIgnore.user} ${cfg.kavitaIgnore.group} - "
      + "# build-cbz-summary sidecars (Magiv3 detections, screenplays): not books\\n**/.magiv/**\\n**/.screenplay/**\\n"
    ) cfg.kavitaIgnore.folders;
  };
}
