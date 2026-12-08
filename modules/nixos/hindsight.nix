{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.hindsight;
in
{
  options.services.hindsight = {
    enable = lib.mkEnableOption "the Hindsight memory server";

    package = lib.mkPackageOption pkgs "hindsight-api-slim" { };

    host = lib.mkOption {
      type = lib.types.str;
      default = "127.0.0.1";
      description = "Address on which the Hindsight API listens.";
    };

    port = lib.mkOption {
      type = lib.types.port;
      default = 8888;
      description = "Port on which the Hindsight API listens.";
    };

    stateDir = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/hindsight";
      description = "Writable state and cache directory for Hindsight.";
    };

    environmentFile = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "Environment file containing Hindsight credentials.";
    };

    extraEnvironment = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      description = ''
        Additional Hindsight environment variables. Do not put credentials here:
        use environmentFile instead.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    users.users.hindsight = {
      isSystemUser = true;
      group = "hindsight";
      home = cfg.stateDir;
    };
    users.groups.hindsight = { };

    services.postgresql = {
      enable = true;
      extensions = ps: [ ps.pgvector ];
      ensureDatabases = [ "hindsight" ];
      ensureUsers = [
        {
          name = "hindsight";
          ensureDBOwnership = true;
        }
      ];
    };

    systemd.tmpfiles.rules = [
      "d ${cfg.stateDir} 0700 hindsight hindsight - -"
    ];

    systemd.services.hindsight-postgresql-init = {
      description = "Initialize the Hindsight database";
      requires = [ "postgresql-setup.service" ];
      after = [ "postgresql-setup.service" ];
      before = [ "hindsight.service" ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        User = "postgres";
        ExecStart = "${config.services.postgresql.package}/bin/psql -v ON_ERROR_STOP=1 -d hindsight -c 'CREATE EXTENSION IF NOT EXISTS vector'";
      };
    };

    systemd.services.hindsight = {
      description = "Hindsight memory server";
      wantedBy = [ "multi-user.target" ];
      requires = [
        "postgresql.service"
        "hindsight-postgresql-init.service"
      ];
      after = [
        "network.target"
        "postgresql.service"
        "hindsight-postgresql-init.service"
      ];
      environment = cfg.extraEnvironment // {
        HOME = cfg.stateDir;
        HINDSIGHT_API_HOST = cfg.host;
        HINDSIGHT_API_PORT = toString cfg.port;
        # Hindsight's migration URL normalization needs a non-empty authority.
        HINDSIGHT_API_DATABASE_URL = "postgresql://hindsight@/hindsight?host=/run/postgresql";
        HINDSIGHT_API_WORKER_ID = "hindsight";
      };
      serviceConfig = {
        User = "hindsight";
        Group = "hindsight";
        WorkingDirectory = cfg.stateDir;
        EnvironmentFile = lib.optional (cfg.environmentFile != null) cfg.environmentFile;
        ExecStart = lib.getExe cfg.package;
        Restart = "on-failure";
        RestartSec = 5;
        TimeoutStopSec = 75;
        NoNewPrivileges = true;
        PrivateTmp = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ReadWritePaths = [ cfg.stateDir ];
      };
    };
  };
}
