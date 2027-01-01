# The "researcher" Hermes profile (its SOUL is researcher.SOUL.md beside this file).
# Shared values come from ../default.nix as the `hermes` module argument.
{
  pkgs,
  lib,
  config,
  osConfig,
  hermes,
  ...
}:
let
  inherit (hermes)
    cardStaleTimeout
    cardCompression
    lemonadeUrl
    hostPrimaryLLMs
    hindsightEnabled
    hermesHome
    hermesProjectsRoot
    agentWorkerKey
    billPrimaryLLMs
    viaBill
    billContextLength
    inklingContextLength
    ;
in
{
  services.hermes-agent = {
    # The "researcher" profile: reads and verifies (docs, upstream issues, the
    # repos), never changes anything. Nix-owned like the worker's, and in the
    # same sandbox: its shell runs as agent-worker, which reads the shared
    # clones but holds no credentials. Web tools run in the Hermes process.
    # Its .env (LEMONADE_API_KEY, web keys) is hand-made, as the worker's is.
    hermesHomeFiles."profiles/researcher/config.yaml" =
      (pkgs.formats.yaml { }).generate "hermes-researcher-config.yaml"
        {
          providers.lemonade-local = {
            api = lemonadeUrl;
            key_env = "LEMONADE_API_KEY";
          };
          # barliman's Inkling while bill is away, which a model trial there makes
          # it for hours. Without this the card blocks at once (2027-01-01).
          fallback_providers = [
            {
              provider = "custom";
              model = pkgs.my-sd-models.machinePrimaryLLMs.barliman.hermes;
              base_url = lemonadeUrl;
            }
          ];
          # The build team's planning model (lead, retro), else the fast one.
          model =
            if billPrimaryLLMs != null then
              {
                provider = "lemonade-local";
                default = viaBill billPrimaryLLMs.planning;
                context_length = billContextLength;
              }
            else
              {
                provider = "lemonade-local";
                default = hostPrimaryLLMs.hermesFast;
                context_length = inklingContextLength;
              };
          terminal = {
            backend = "ssh";
            ssh_host = "127.0.0.1";
            ssh_user = osConfig.services.agent-worker.user;
            ssh_key = agentWorkerKey;
            cwd = osConfig.services.agent-worker.home;
          };
          approvals.mode = "off";
          memory.provider = if hindsightEnabled then "hindsight" else "";
          # Explicit, so toolsets added by future Hermes updates stay off.
          platform_toolsets.cli = [
            "terminal"
            "file"
            "code_execution"
            "web"
            "browser"
            "vision"
            "memory"
            "session_search"
            "skills"
            "todo"
          ];
          tools.tool_search.enabled = "off";
          skills.external_dirs = [
            config.services.hermes-build-team.skillsDir
            # youtube-content and model-trials, for the weekly AI scout card
            # (hosts/common/optional/services/hermes-ai-scout.nix).
            "${hermesHome}/skills/media"
          ];
          agent.local_stream_stale_timeout = cardStaleTimeout;
          compression = cardCompression;
          agent.run_budget_seconds = 14400;
          # bill's Qwen4 rejects Hermes's default "medium", and Hermes then
          # retries at "low" (as for the lead and retro): send that at once.
          agent.reasoning_overrides = lib.optionalAttrs (billPrimaryLLMs != null) {
            ${viaBill billPrimaryLLMs.planning} = "low";
          };
          # Session titles on the loaded Inkling, as for the build team.
          auxiliary.title_generation = {
            provider = "lemonade-local";
            model = hostPrimaryLLMs.hermesFast;
          };
        };
    hermesHomeFiles."profiles/researcher/profile.yaml" =
      (pkgs.formats.yaml { }).generate "hermes-researcher-profile.yaml"
        {
          display_name = "Rachel the Researcher"; # only a label: everything else uses "researcher"
          description = "Research bot: reads web docs, papers, repo source; verifies claims with citations; writes markdown findings. Never edits repos or deploys.";
          description_auto = false;
        };

    hermesHomeFiles."profiles/researcher/SOUL.md" =
      builtins.replaceStrings
        [ "@hermesProjectsRoot@" "@scopeRule@" ]
        [ hermesProjectsRoot config.services.hermes-build-team.scopeRule ]
        (builtins.readFile ./researcher.SOUL.md);
  };
}
