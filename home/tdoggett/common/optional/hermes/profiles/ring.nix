# The "ring" Hermes profile (its SOUL is souls/ring.md in private-ai-sources).
# Shared values come from ../default.nix as the `hermes` module argument.
{
  pkgs,
  lib,
  config,
  configVars,
  inputs,
  hermes,
  ...
}:
let
  inherit (hermes)
    ringTopic
    ringToolsets
    lemonadeUrl
    hostPrimaryLLMs
    hindsightEnabled
    hindsightProfiles
    ;
in
{
  services.hermes-agent = {
    # The "ring" profile: Index 01 ring requests (the index01 webhook route
    # in ../default.nix) and the phone replies to their answers, kept out of the main
    # profile's chat history. Same chat model, the same Hubitat and TickTick
    # MCP servers, and the main profile's Hindsight bank (hindsightProfiles),
    # but only ringToolsets, on every platform it serves. Its ntfy adapter
    # uses its own topic and account (hermes-ring.env, linked as its .env by
    # hermes-system's profileEnvTemplates or the activation step in ../default.nix).
    # Nix-owned, like the worker's.
    hermesHomeFiles."profiles/ring/config.yaml" =
      (pkgs.formats.yaml { }).generate "hermes-ring-config.yaml"
        (
          {
            providers.lemonade-local = {
              api = lemonadeUrl;
              key_env = "LEMONADE_API_KEY";
            };
            model = {
              provider = "lemonade-local";
              default = hostPrimaryLLMs.hermesFast;
            };
            approvals = {
              mode = "manual";
              unattended_mode = "deny";
              cron_mode = "deny";
              single_query_mode = "deny";
            };
            agent.reasoning_effort = "medium";
            mcp_servers = {
              inherit (config.services.hermes-agent.settings.mcp_servers) hubitat ticktick;
            };
            platform_toolsets = {
              cli = ringToolsets;
              ntfy = ringToolsets;
              webhook = ringToolsets;
            };
            # Token from NTFY_TOKEN in the profile's .env
            platforms.ntfy = {
              enabled = true;
              extra = {
                server = "https://${configVars.networking.subdomains.ntfy}.${configVars.homeDomain}";
                topic = ringTopic;
                publish_topic = ringTopic;
                markdown = true;
              };
            };
          }
          // lib.optionalAttrs hindsightEnabled {
            memory.provider = "hindsight";
          }
        );

    hermesHomeFiles."profiles/ring/profile.yaml" =
      (pkgs.formats.yaml { }).generate "hermes-ring-profile.yaml"
        {
          display_name = "Iris the Index Responder"; # only a label: everything else uses "ring"
          description = "Answers the owner's Index 01 ring requests. Has no shell, files or board: never assign it a card.";
          description_auto = false;
        };

    hermesHomeFiles."profiles/ring/SOUL.md" = builtins.readFile inputs.private-ai-sources.souls.ring;
  };
}
