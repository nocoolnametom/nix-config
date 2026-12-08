###############################################################################
#
#  Olla: one endpoint in front of several LLM servers
#
#  Each request goes to one of the backends that serve the model it names; with
#  the default `least-connections` balancer, to the one with the fewest
#  requests in flight through Olla (ties rotate). A model no backend serves is
#  refused (404), never sent elsewhere.
#
#  `models` lists what is offered: only those names are discovered on each
#  backend, so a backend's other models (and any passthroughs it lists that
#  could route a request back through Olla) stay out. Every backend must serve
#  an offered model under the same name, with the same weights and options.
#
#  Clients use http://<host>:<port>/olla/proxy/v1 (OpenAI-compatible: /models,
#  /chat/completions, ...).
#
###############################################################################
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.olla;
  credentialName = name: "token-${name}";
  stateDir = "/var/lib/olla";

  backend = lib.types.submodule {
    options = {
      url = lib.mkOption {
        type = lib.types.str;
        example = "http://127.0.0.1:8000";
        description = "Base URL of the server (no API path).";
      };
      type = lib.mkOption {
        type = lib.types.str;
        default = "openai-compatible";
        example = "lemonade";
        description = ''
          Olla platform profile: lemonade, llamacpp, ollama, lm-studio, vllm,
          sglang, litellm, openai-compatible, ... It sets the API paths Olla
          uses for health checks, model discovery and requests.
        '';
      };
      modelUrl = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "/api/v1/models";
        description = "Model list path; null uses the profile's.";
      };
      healthCheckUrl = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "/api/v1/health";
        description = "Health check path; null uses the profile's.";
      };
      tokenFile = lib.mkOption {
        type = lib.types.nullOr lib.types.path;
        default = null;
        description = ''
          File holding the bearer token Olla sends to this backend. Passed in
          as a systemd credential, so it may be readable by root only.
        '';
      };
      priority = lib.mkOption {
        type = lib.types.ints.between 0 100;
        default = 100;
        description = "Used by the `priority` balancer: higher tiers are tried first.";
      };
    };
  };

  settings = lib.recursiveUpdate {
    server = {
      inherit (cfg) host port;
      request_logging = false;
    };
    proxy = {
      load_balancer = cfg.loadBalancer;
      # Servers that load a model on its first request (Lemonade, llama-swap,
      # Ollama) and thinking models can take minutes before and while
      # answering.
      response_header_timeout = "10m";
      response_timeout = "60m";
      read_timeout = "30m";
    };
    discovery = {
      type = "static";
      static.endpoints = lib.mapAttrsToList (
        name: b:
        {
          inherit name;
          inherit (b) url type priority;
          # Generous: a server busy loading a model can take several seconds
          # to answer its health check, and a timed-out check takes the
          # backend out of rotation (seen with Lemonade: 5 s while loading a
          # 35B model, against a 5 s timeout).
          check_interval = "30s";
          check_timeout = "20s";
          model_filter.include = cfg.models;
        }
        // lib.optionalAttrs (b.modelUrl != null) { model_url = b.modelUrl; }
        // lib.optionalAttrs (b.healthCheckUrl != null) { health_check_url = b.healthCheckUrl; }
        // lib.optionalAttrs (b.tokenFile != null) {
          auth = {
            type = "bearer";
            token_file = "/run/credentials/olla.service/${credentialName name}";
          };
        }
      ) cfg.backends;
      # Newly pulled models show up without waiting the default 5 minutes.
      model_discovery.interval = "1m";
    };
    logging = {
      level = "info";
      format = "text";
      output = "stdout";
    };
    # The package does not build the web dashboard.
    dashboard.enabled = false;
  } cfg.extraSettings;

  configFile = (pkgs.formats.yaml { }).generate "olla.yaml" settings;
in
{
  options.services.olla = {
    enable = lib.mkEnableOption "Olla, a proxy and load balancer for LLM servers";

    package = lib.mkPackageOption pkgs "olla" { };

    host = lib.mkOption {
      type = lib.types.str;
      default = "127.0.0.1";
      description = "Address Olla listens on.";
    };

    port = lib.mkOption {
      type = lib.types.port;
      default = 40114;
      description = "Port Olla listens on.";
    };

    loadBalancer = lib.mkOption {
      type = lib.types.enum [
        "least-connections"
        "round-robin"
        "priority"
      ];
      default = "least-connections";
      description = "How Olla picks among the backends that serve a requested model.";
    };

    backends = lib.mkOption {
      type = lib.types.attrsOf backend;
      default = { };
      description = "The servers to balance across, by name.";
    };

    models = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      example = [ "Qwen3-Coder-30B-A3B-Instruct-GGUF" ];
      description = ''
        Model names, as the backends list them (`*` wildcards allowed), that
        Olla offers. Nothing else on the backends is visible through it.
      '';
    };

    extraSettings = lib.mkOption {
      type = (pkgs.formats.yaml { }).type;
      default = { };
      description = "Merged over the generated configuration (see upstream's config.yaml for the keys).";
    };
  };

  config = lib.mkIf cfg.enable {
    systemd.services.olla = {
      description = "Olla LLM proxy and load balancer";
      wantedBy = [ "multi-user.target" ];
      wants = [ "network-online.target" ];
      after = [ "network-online.target" ];
      environment.OLLA_CONFIG_FILE = configFile;
      serviceConfig = {
        # Olla reads its platform profiles (lemonade.yaml, ...) from
        # ./config/profiles and writes ./logs, so it runs in a state
        # directory with a link to the package's profiles.
        ExecStartPre = "${lib.getExe' pkgs.coreutils "ln"} -sfn ${cfg.package}/share/olla/config ${stateDir}/config";
        ExecStart = lib.getExe cfg.package;
        DynamicUser = true;
        StateDirectory = "olla";
        WorkingDirectory = stateDir;
        LoadCredential = lib.mapAttrsToList (name: b: "${credentialName name}:${b.tokenFile}") (
          lib.filterAttrs (_: b: b.tokenFile != null) cfg.backends
        );
        Restart = "on-failure";
        RestartSec = 5;

        CapabilityBoundingSet = "";
        NoNewPrivileges = true;
        PrivateDevices = true;
        PrivateTmp = true;
        ProtectHome = true;
        ProtectSystem = "strict";
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectControlGroups = true;
        RestrictAddressFamilies = [
          "AF_INET"
          "AF_INET6"
          "AF_UNIX"
        ];
        RestrictNamespaces = true;
        LockPersonality = true;
        MemoryDenyWriteExecute = true;
        SystemCallArchitectures = "native";
      };
    };
  };
}
