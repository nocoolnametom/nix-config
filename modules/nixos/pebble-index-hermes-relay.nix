###############################################################################
#
#  Pebble Index 01 -> Hermes Agent webhook relay
#
#  The Index 01 ring's companion app POSTs each recording to one webhook as
#  multipart/form-data, signed with its "Index webhook v1" HMAC-SHA256 scheme
#  (X-Index-Signature over the version, X-Index-Timestamp, X-Index-Delivery,
#  X-Index-Trigger, X-Index-Test and the raw body). Hermes's webhook platform
#  reads only JSON or form-encoded bodies and signs differently, so this relay
#  sits between them:
#
#    POST /webhooks/<route>  verify the ring's signature (timestamp within
#                            `timestampWindow`), drop repeated delivery ids,
#                            turn the form fields into JSON (audio dropped),
#                            sign it with Hermes's generic V2 scheme and
#                            forward it to <hermesWebhookRoot>/webhooks/<route>.
#                            While Hermes is unreachable, deliveries are kept in
#                            SQLite and retried with backoff.
#    GET  /health            queue depth and the last forward's outcome.
#
#  Each route needs WEBHOOK_SECRET_<ROUTE> in `environmentFile` (route name
#  uppercased, other characters as `_`): the ring's signing secret, which is
#  also the Hermes route's secret. Routes without one are rejected.
#
#  The relay listens on all interfaces; `openFirewall` opens `port`.
#
###############################################################################
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.pebble-index-hermes-relay;
in
{
  options.services.pebble-index-hermes-relay = {
    enable = lib.mkEnableOption "the Pebble Index 01 to Hermes Agent webhook relay";

    package = lib.mkPackageOption pkgs "pebble-index-hermes-relay" { };

    port = lib.mkOption {
      type = lib.types.port;
      default = 8655;
      description = "Port the relay listens on.";
    };

    openFirewall = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Open `port` in the firewall.";
    };

    hermesWebhookRoot = lib.mkOption {
      type = lib.types.str;
      default = "http://127.0.0.1:8644";
      description = "Origin of the Hermes webhook listener; the request path is appended as received.";
    };

    timestampWindow = lib.mkOption {
      type = lib.types.ints.positive;
      default = 300;
      description = "Largest accepted difference, in seconds, between X-Index-Timestamp and now.";
    };

    environmentFile = lib.mkOption {
      type = lib.types.path;
      example = "/run/secrets/pebble-index-hermes-relay.env";
      description = ''
        File with one `WEBHOOK_SECRET_<ROUTE>=<secret>` line per route. Read
        by systemd, so it may be readable by root only.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    systemd.services.pebble-index-hermes-relay = {
      description = "Pebble Index 01 to Hermes Agent webhook relay";
      wantedBy = [ "multi-user.target" ];
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];

      environment = {
        PORT = toString cfg.port;
        HERMES_WEBHOOK_ROOT = cfg.hermesWebhookRoot;
        DATA_DIR = "/var/lib/pebble-index-hermes-relay";
        TIMESTAMP_WINDOW_SECONDS = toString cfg.timestampWindow;
      };

      serviceConfig = {
        ExecStart = lib.getExe cfg.package;
        EnvironmentFile = cfg.environmentFile;
        DynamicUser = true;
        # The SQLite delivery log and retry buffer
        StateDirectory = "pebble-index-hermes-relay";
        StateDirectoryMode = "0700";
        Restart = "on-failure";
        RestartSec = 5;

        CapabilityBoundingSet = "";
        LockPersonality = true;
        NoNewPrivileges = true;
        PrivateDevices = true;
        PrivateTmp = true;
        ProtectClock = true;
        ProtectControlGroups = true;
        ProtectHome = true;
        ProtectHostname = true;
        ProtectKernelLogs = true;
        ProtectKernelModules = true;
        ProtectKernelTunables = true;
        ProtectSystem = "strict";
        RestrictAddressFamilies = [
          "AF_INET"
          "AF_INET6"
        ];
        RestrictNamespaces = true;
        RestrictRealtime = true;
        SystemCallArchitectures = "native";
        UMask = "0077";
      };
    };

    networking.firewall.allowedTCPPorts = lib.mkIf cfg.openFirewall [ cfg.port ];
  };
}
