# immurok Bluetooth fingerprint key: daemon, session agent and PAM.
#
# Mirrors the upstream Linux packaging (github.com/immurok/app-linux-rs,
# packaging/): a hardened system daemon running as its own `immurok` user, a
# D-Bus policy giving that user BlueZ, a polkit rule letting it lock and
# unlock the user's session, and a per-user session agent for dialogs and
# notifications.
#
# Differences from upstream, both because NixOS generates /etc/pam.d:
#  * PAM lines are declared here (`pamServices`), not written by the app's
#    pkexec helper; the PAM pages in the GUI/TUI can only show the state.
#  * The module goes in as `sufficient`, at the spot nixpkgs uses for
#    fprintd, so the password still works when the key is absent.
#
# Screen unlock does not go through PAM at all (upstream's PAM module ignores
# the graphical unlock service on purpose): the daemon watches logind's
# LockedHint and calls `loginctl unlock-session` on a matching touch. That
# works with lock screens that set LockedHint (KDE, GNOME), not with
# swaylock/i3lock.
#
# Named my-immurok so it can't clash with an official module later.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.my-immurok;
  pamModule = "${cfg.package}/lib/security/pam_immurok.so";
in
{
  options.services.my-immurok = {
    enable = lib.mkEnableOption "the immurok Bluetooth fingerprint key";

    package = lib.mkPackageOption pkgs "my-immurok" { };

    pamServices = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [
        "sudo"
        "polkit-1"
      ];
      example = [
        "sudo"
        "polkit-1"
        "login"
      ];
      description = ''
        PAM services that accept a fingerprint on the key in place of the
        password (upstream's defaults are sudo and polkit-1). The graphical
        screen unlock is not a PAM service here; see `screenUnlock`.
      '';
    };

    screenUnlock = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Let the daemon lock and unlock the active session through logind
        (touch the key to unlock). Adds a polkit rule for the `immurok` user.
      '';
    };

    daemonArgs = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Extra arguments for immurok-daemon.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = config.hardware.bluetooth.enable;
        message = "services.my-immurok needs hardware.bluetooth.enable (the key talks over Bluetooth LE through BlueZ).";
      }
    ];

    environment.systemPackages = [ cfg.package ];
    services.dbus.packages = [ cfg.package ];

    users.users.immurok = {
      isSystemUser = true;
      group = "immurok";
      description = "immurok fingerprint daemon";
    };
    users.groups.immurok = { };

    security.polkit.enable = true;
    security.polkit.extraConfig = lib.mkIf cfg.screenUnlock ''
      // immurok: let the daemon lock and unlock the active session
      // (Lock() and Unlock() both map to this action).
      polkit.addRule(function(action, subject) {
        if (subject.user == "immurok" &&
            action.id == "org.freedesktop.login1.lock-sessions") {
          return polkit.Result.YES;
        }
      });
    '';

    # Upstream's unit, with the binary path and arguments from Nix
    systemd.services.immurok-daemon = {
      description = "immurok BLE fingerprint authentication daemon";
      after = [
        "bluetooth.target"
        "dbus.service"
      ];
      wants = [ "bluetooth.target" ];
      wantedBy = [ "multi-user.target" ];
      serviceConfig = {
        Type = "simple";
        ExecStart = lib.escapeShellArgs ([ "${cfg.package}/bin/immurok-daemon" ] ++ cfg.daemonArgs);
        User = "immurok";
        Group = "immurok";
        # /run/immurok holds the PAM socket the module connects to
        RuntimeDirectory = "immurok";
        RuntimeDirectoryMode = "0755";
        RuntimeDirectoryPreserve = true;
        # Pairing and key material
        StateDirectory = "immurok";
        StateDirectoryMode = "0700";
        LogsDirectory = "immurok";
        LogsDirectoryMode = "0750";
        Restart = "on-failure";
        RestartSec = 5;
        NoNewPrivileges = true;
        ProtectHome = true;
        ProtectSystem = "strict";
        PrivateTmp = true;
        ProtectControlGroups = true;
        ProtectKernelModules = true;
        ProtectKernelTunables = true;
        RestrictNamespaces = true;
        RestrictRealtime = true;
        RestrictSUIDSGID = true;
        LockPersonality = true;
        RestrictAddressFamilies = [
          "AF_UNIX"
          "AF_NETLINK"
        ];
      };
    };

    # Dialogs, notifications and ~/.ssh/config, in each user's session
    systemd.user.services.immurok-session-agent = {
      description = "immurok session agent (dialogs, notifications, ~/.ssh/config)";
      wantedBy = [ "default.target" ];
      after = [ "default.target" ];
      serviceConfig = {
        Type = "simple";
        ExecStart = "${cfg.package}/bin/immurok-session-agent";
        Restart = "always";
        RestartSec = 2;
      };
    };

    security.pam.services = lib.genAttrs cfg.pamServices (service: {
      rules.auth.immurok = {
        control = "sufficient";
        modulePath = pamModule;
        # Right after where nixpkgs puts fprintd: before the password check
        order = config.security.pam.services.${service}.rules.auth.fprintd.order + 10;
      };
    });
  };
}
