###############################################################################
#
#  Nightly Hindsight backup to feanor
#
#  Hindsight's memories live only in its PostgreSQL database. This dumps it,
#  and uploads the dump to feanor's NetBackup share, from where feanor's borg
#  job (daily, 00:00) keeps its history and copies it offsite. So one file is
#  enough here; older versions are in borg.
#
#  The upload uses smbclient as root, not hosts/common/optional/
#  feanor-smb-shares.nix: those mounts are open to every local user, and this
#  machine runs agents. The login is the same sops secret,
#  `feanor-smb-primary-secrets`.
#
#  Restore, on a machine that runs Hindsight:
#    systemctl stop hindsight
#    sudo -u postgres pg_restore --clean --if-exists -d hindsight hindsight.dump
#    systemctl start hindsight
#
###############################################################################
{
  config,
  lib,
  pkgs,
  configVars,
  ...
}:
let
  credentials = config.sops.secrets."feanor-smb-primary-secrets".path;
  postgres = config.services.postgresql;

  backup = pkgs.writeShellApplication {
    name = "hindsight-backup";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.diffutils
      pkgs.gnugrep
      pkgs.samba
      pkgs.util-linux
      postgres.finalPackage
    ];
    # RUNTIME_DIRECTORY is the unit's private folder; it goes when it ends.
    text = ''
      cd "$RUNTIME_DIRECTORY"
      smb() {
        smbclient "$SHARE" -A "$CREDENTIALS" -m SMB3 -D "$1" -c "$2"
      }

      runuser -u postgres -- pg_dump --format=custom hindsight >hindsight.dump
      # An unreadable dump must not replace last night's good one.
      pg_restore --list hindsight.dump >contents
      grep -q "TABLE DATA" contents ||
        { echo "the dump has no table data" >&2; exit 1; }

      # mkdir fails once the folders exist; the upload shows if they don't.
      smb / 'mkdir Hosts' || true
      smb Hosts "mkdir $FOLDER" || true
      # Upload beside the old copy, read it back, and only then replace it.
      smb "Hosts/$FOLDER" 'put hindsight.dump hindsight.dump.new'
      smb "Hosts/$FOLDER" 'get hindsight.dump.new uploaded.dump'
      cmp hindsight.dump uploaded.dump
      smb "Hosts/$FOLDER" 'rename hindsight.dump.new hindsight.dump -f'
      echo "uploaded $(stat -c %s hindsight.dump) bytes"
    '';
  };
in
{
  config = lib.mkIf config.services.hindsight.enable {
    sops.secrets."feanor-smb-primary-secrets".mode = "0400";

    systemd.services.hindsight-backup = {
      description = "Back up the Hindsight database to feanor";
      wants = [ "network-online.target" ];
      requires = [ "postgresql.service" ];
      after = [
        "network-online.target"
        "postgresql.service"
        "hindsight-postgresql-init.service"
      ];
      environment = {
        CREDENTIALS = credentials;
        SHARE = "//${configVars.networking.subnets.feanor.ip}/NetBackup";
        FOLDER = config.networking.hostName;
      };
      serviceConfig = {
        Type = "oneshot";
        ExecStart = lib.getExe backup;
        RuntimeDirectory = "hindsight-backup";
        RuntimeDirectoryMode = "0700";
        TimeoutStartSec = "30min";
        Nice = 15;
        IOWeight = 30;
      };
    };
    systemd.timers.hindsight-backup = {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "*-*-* 23:15:00"; # before feanor's borg job
        Persistent = true;
      };
    };

    services.systemd-failure-alert.additional-services = [ "hindsight-backup" ];
  };
}
