###############################################################################
#
#  Lemonade pool: Olla (modules/nixos/olla.nix) over this host's Lemonade and
#  its peers', offered back through this host's Lemonade as the `pool` cloud
#  provider.
#
#  A client asks this host's Lemonade for pool.<model>; Lemonade forwards it to
#  Olla, which sends it to whichever host serving the model has the fewest
#  requests in flight through the pool. The peers' own provider names
#  (bill.<model>, ...) still go to that host only.
#
#  Pooled by default: the custom models (my-sd-models customModels) whose
#  definitions are identical in this host's catalog and every peer's, which
#  for the Qwen4 entry is nix/lemonade-pooled.nix there. A model defined
#  differently anywhere is left out rather than served unevenly.
#
#  To roll back, drop this import: clients on bill.<model> are untouched.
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
  cfg = config.services.olla.lemonadePool;
  hostName = config.networking.hostName;
  lemonadePort = toString configVars.networking.ports.tcp.lemonade;
  catalogs = pkgs.my-sd-models.machineLemonadeModels or { };
  customModelsOf = host: (catalogs.${host} or { }).customModels or { };
  shared = lib.filterAttrs (
    name: entry: lib.all (peer: (customModelsOf peer).${name} or null == entry) cfg.peers
  ) (customModelsOf hostName);
  apiKey = config.sops.secrets."homelab/lemonade/api-key".path;
  lemonadeBackend = url: {
    inherit url;
    type = "lemonade";
    modelUrl = "/api/v1/models";
    healthCheckUrl = "/api/v1/health";
    tokenFile = apiKey;
  };
in
{
  options.services.olla.lemonadePool = {
    peers = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "bill" ];
      description = "Other hosts (configVars.networking.subnets names) whose Lemonade joins the pool.";
    };
    models = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = lib.attrNames shared;
      defaultText = lib.literalMD "custom models defined identically on this host and every peer";
      description = "Models offered as pool.<model>.";
    };
  };

  config = {
    services.olla = {
      enable = true;
      port = configVars.networking.ports.tcp.olla;
      inherit (cfg) models;
      backends = {
        ${hostName} = lemonadeBackend "http://127.0.0.1:${lemonadePort}";
      }
      // lib.genAttrs cfg.peers (
        peer: lemonadeBackend "http://${configVars.networking.subnets.${peer}.ip}:${lemonadePort}"
      );
    };

    hardware.amd-npu.lemonade.settings.cloud_providers = [
      {
        name = "pool";
        base_url = "http://127.0.0.1:${toString config.services.olla.port}/olla/proxy/v1";
        allow_insecure_http = true;
      }
    ];

    # Olla checks no key (it listens on localhost and adds the Lemonade key
    # itself for each backend), but Lemonade discovers no models for a
    # provider without one (models_discovered 0), so give it the same key.
    sops.templates."lemonade-pool.env" = {
      content = ''
        LEMONADE_POOL_API_KEY=${config.sops.placeholder."homelab/lemonade/api-key"}
      '';
      restartUnits = [ "lemond.service" ];
    };

    systemd.services.lemond = {
      wants = [ "olla.service" ];
      after = [ "olla.service" ];
      serviceConfig.EnvironmentFile = [ config.sops.templates."lemonade-pool.env".path ];
    };

    # Lemonade asks a provider for its models once, when it starts, but Olla
    # only knows them once its backends answer, and this host's Lemonade is
    # one of them: started together (every deploy that restarts either),
    # Lemonade finds the pool empty and keeps it empty. So after either
    # starts, wait until Olla lists models, then have Lemonade discover them
    # again. Registering the provider anew with the same settings
    # (POST /v1/install) does that; POST /v1/cloud/auth would too, but it
    # refuses (409) while LEMONADE_POOL_API_KEY is set.
    systemd.services.lemonade-pool-refresh = {
      description = "Refresh Lemonade's pool.* models from Olla";
      wantedBy = [
        "lemond.service"
        "olla.service"
      ];
      after = [
        "lemond.service"
        "olla.service"
      ];
      path = [
        pkgs.curl
        pkgs.jq
      ];
      script = ''
        key=$(cat ${apiKey})
        olla=http://127.0.0.1:${toString config.services.olla.port}
        lemonade=http://127.0.0.1:${lemonadePort}
        # Olla checks its backends every 30 s; allow a few rounds.
        for _ in $(seq 60); do
          if curl -sf "$olla/olla/proxy/v1/models" | jq -e '.data | length > 0' >/dev/null; then
            curl -sf -H "Authorization: Bearer $key" -H "Content-Type: application/json" \
              -d "$(jq -n --arg url "$olla/olla/proxy/v1" \
                '{backend: "cloud", provider: "pool", base_url: $url, allow_insecure_http: true}')" \
              "$lemonade/v1/install" |
              jq -e '.models_discovered > 0' >/dev/null &&
              { echo "pool models listed"; exit 0; }
          fi
          sleep 5
        done
        echo "Olla or Lemonade did not list pool models within 5 minutes" >&2
        exit 1
      '';
      # Not oneshot: a deploy would wait for it (up to 5 minutes).
      serviceConfig.Type = "simple";
    };
  };
}
