# Proton Mail Bridge as a headless system service: Proton Mail over plain
# IMAP (127.0.0.1:1143) and SMTP (127.0.0.1:1025), both STARTTLS with a
# self-signed certificate issued for 127.0.0.1. Local programs (e.g. an MCP
# server) use it with the account address and the *Bridge* password, which
# Bridge generates at login; the Proton account password never leaves Bridge.
# Bridge needs a paid Proton plan.
#
# Not nixpkgs's services.protonmail-bridge, which is a user service tied to a
# graphical session. This one runs at boot as its own user. Bridge keeps its
# session in an encrypted vault whose key goes in a keychain; with no desktop
# keyring that is `pass`, backed by a GPG key with no passphrase that the
# service makes on its first start. Anyone who can read stateDir as root can
# therefore use the session.
#
# One-time setup, and again whenever Proton signs Bridge out:
#   sudo proton-bridge-login
# This stops the service and opens Bridge's CLI as the service user. There:
#   login                       Proton account, password, 2FA
#   info                        shows the IMAP username and the Bridge password
#                               for the clients' secrets
#   cert export                 answer with the `exportDir` path printed on entry
#   exit
# and the service starts again. Programs that verify the certificate trust
# `certFile` (e.g. NODE_EXTRA_CA_CERTS); it is public, so it is world-readable.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.proton-bridge;

  exportDir = "${cfg.stateDir}/export";

  path = [
    cfg.package
    pkgs.pass
    pkgs.gnupg
    pkgs.coreutils
  ];

  environment = {
    HOME = cfg.stateDir;
    GNUPGHOME = "${cfg.stateDir}/.gnupg";
    PASSWORD_STORE_DIR = "${cfg.stateDir}/.password-store";
  };

  envExports = lib.concatStringsSep "\n" (
    lib.mapAttrsToList (k: v: "export ${k}=${lib.escapeShellArg v}") environment
  );

  # The pass store Bridge's vault key lives in, on a passphrase-less key so
  # the service never waits for a pinentry. Idempotent.
  keychainSetup = pkgs.writeShellScript "proton-bridge-keychain" ''
    set -euo pipefail
    ${envExports}
    export PATH=${lib.makeBinPath path}
    install -d -m 0700 "$GNUPGHOME"
    if ! gpg --batch --list-secret-keys proton-bridge >/dev/null 2>&1; then
      gpg --batch --pinentry-mode loopback --passphrase "" \
        --quick-gen-key proton-bridge default default never
    fi
    if [ ! -f "$PASSWORD_STORE_DIR/.gpg-id" ]; then
      pass init proton-bridge
    fi
    install -d -m 0755 ${exportDir}
    if [ -f ${exportDir}/cert.pem ]; then chmod 0644 ${exportDir}/cert.pem; fi
    # The private key `cert export` writes beside it is not needed by clients.
    rm -f ${exportDir}/key.pem
  '';

  login = pkgs.writeShellScriptBin "proton-bridge-login" ''
    set -euo pipefail
    if [ "$(id -u)" -ne 0 ]; then
      echo "run with sudo" >&2
      exit 1
    fi
    asUser() {
      ${pkgs.util-linux}/bin/runuser -u ${cfg.user} -- env \
        ${
          lib.concatStringsSep " " (lib.mapAttrsToList (k: v: "${k}=${lib.escapeShellArg v}") environment)
        } \
        PATH=${lib.makeBinPath path} "$@"
    }
    # As the service's UMask: Bridge's cache and vault stay private.
    umask 0077
    systemctl stop proton-bridge.service
    trap 'systemctl start proton-bridge.service' EXIT
    asUser ${keychainSetup}
    echo "Bridge CLI. 'login', then 'info' for the IMAP username and Bridge password,"
    echo "then 'cert export' to: ${exportDir}"
    asUser ${lib.getExe cfg.package} --cli
    asUser ${keychainSetup}
  '';
in
{
  options.services.proton-bridge = {
    enable = lib.mkEnableOption "Proton Mail Bridge as a headless system service" // {
      default = true;
    };
    package = lib.mkPackageOption pkgs "protonmail-bridge" { };
    user = lib.mkOption {
      type = lib.types.str;
      default = "proton-bridge";
      description = "User the service runs as; owns stateDir.";
    };
    stateDir = lib.mkOption {
      type = lib.types.path;
      default = "/var/lib/proton-bridge";
      description = "Bridge's home: its vault, mail cache, GPG key and pass store.";
    };
    certFile = lib.mkOption {
      type = lib.types.path;
      default = "${exportDir}/cert.pem";
      readOnly = true;
      description = "Bridge's TLS certificate, once exported with proton-bridge-login.";
    };
  };

  config = lib.mkIf cfg.enable {
    users.users.${cfg.user} = {
      isSystemUser = true;
      group = cfg.user;
      home = cfg.stateDir;
    };
    users.groups.${cfg.user} = { };

    # Traversable (not listable) so other users reach certFile; everything
    # secret below it is 0700.
    systemd.tmpfiles.rules = [ "d ${cfg.stateDir} 0711 ${cfg.user} ${cfg.user} -" ];

    environment.systemPackages = [ login ];

    systemd.services.proton-bridge = {
      description = "Proton Mail Bridge (IMAP/SMTP on 127.0.0.1)";
      wantedBy = [ "multi-user.target" ];
      wants = [ "network-online.target" ];
      after = [ "network-online.target" ];
      inherit path environment;
      serviceConfig = {
        User = cfg.user;
        Group = cfg.user;
        ExecStartPre = keychainSetup;
        ExecStart = "${lib.getExe cfg.package} --noninteractive";
        Restart = "always";
        RestartSec = 10;
        UMask = "0077";
        NoNewPrivileges = true;
        PrivateTmp = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ReadWritePaths = [ cfg.stateDir ];
      };
    };
  };
}
