{
  pkgs,
  lib,
  config,
  configVars,
  osConfig,
  ...
}:
{
  imports = [
    ########################## Required Configs ###########################
    common/core # required - remember to include a sops config below!

    #################### Host-specific Optional Configs ####################
    common/optional/sops.nix
    common/optional/git.nix
    common/optional/jj.nix
    common/optional/public-repo-guard.nix
    common/optional/devenv.nix
    common/optional/notification-leds.nix
    common/optional/smolcoder.nix

    ############### Service Configurations (Enable below) #################
    common/optional/services/gpg-agent.nix
    common/optional/services/smolcoder-web.nix
    common/optional/services/syncthing.nix
    common/optional/services/notify-email.nix # `notify-email` for cron jobs that email the owner

    common/optional/hermes # Hermes Agent: service, profiles and SOULs
  ];

  # smolcoder's web UI on bill's "coding" model, through Olla's Lemonade
  # route: Olla adds the Lemonade key that smolcoder can't send, and sends the
  # model to bill, the only host serving it. This host's Olla (hosts/barliman)
  # routes it and maps the ":latest" name smolcoder sends to it. The
  # window is bill's (n_ctx 262144), so smolcoder's num_ctx causes no reload.
  services.smolcoder-web = {
    ollamaHost = "http://127.0.0.1:${toString osConfig.services.olla.port}/olla/lemonade";
    # Olla must offer it, under the name Lemonade lists (no `user.`).
    model = lib.removePrefix "user." pkgs.my-sd-models.machinePrimaryLLMs.bill.coding;
    contextWindow = 262144;
  };
  assertions = [
    {
      assertion = lib.elem config.services.smolcoder-web.model osConfig.services.olla.models;
      message = "smolcoder-web's model ${config.services.smolcoder-web.model} is not in services.olla.models (hosts/barliman), so Olla would not route it.";
    }
  ];

  # YNAB MCP server (stdio, read-only): token from the sops-rendered
  # /run/secrets/ynab/hermes-api-key (see hosts/barliman/default.nix). The
  # server is spawned per session by Hermes; no daemon/service. Do not set
  # YNAB_ALLOW_WRITES.
  services.hermes-agent.settings.mcp_servers.ynab = {
    command = lib.getExe pkgs.ynab-mcp-server;
    env.YNAB_API_TOKEN_FILE = "/run/secrets/ynab/hermes-api-key";
  };

  # Amazon Orders MCP server (stdio, read-only): local stdio subcommand with
  # no host-side configuration beyond the binary. The server owns its Amazon
  # session locally — no cookies, tokens or credentials in this file, no
  # secrets in nix-config. No write/purchase actions.
  services.hermes-agent.settings.mcp_servers.amazon-orders = {
    command = lib.getExe pkgs.amazon-orders-mcp;
  };

  programs.git.settings.user.email = configVars.gitHubEmail;

  # Custom packages are already overlaid into the provided `pkgs`
  home.packages = with pkgs; [
    handbrake
  ];

  home = {
    stateVersion = "26.05";
    username = configVars.username;
    homeDirectory = lib.mkForce "/home/${configVars.username}";
    sessionVariables.TERM = lib.mkForce "xterm-256color";
    sessionVariables.TERMINAL = lib.mkForce "";
  };
}
