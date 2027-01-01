# The "lab" Hermes profile (its SOUL is lab.SOUL.md beside this file).
# Shared values come from ../default.nix as the `hermes` module argument.
{
  lib,
  pkgs,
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
    hermesProjectsRoot
    hermesHome
    limitedRepos
    agentWorkerKey
    inklingModel
    ;
in
{
  services.hermes-agent = {
    # The "lab" profile: the coding agent for limited-access projects (the
    # repos marked `limited` in nix-secrets' github.hermesRepos). Like the
    # worker (same sandbox and model) but offline: local providers only
    # and no web, browser or vision tools, so the material it reads can't
    # leave through a search or a page fetch. Compute is on bill and smeagol
    # (agent-target.nix persistentJobs), whose accounts it reaches over SSH.
    hermesHomeFiles."profiles/lab/config.yaml" =
      (pkgs.formats.yaml { }).generate "hermes-lab-config.yaml"
        {
          providers.lemonade-local = {
            api = lemonadeUrl;
            key_env = "LEMONADE_API_KEY";
          };
          fallback_providers = [
            {
              provider = "custom";
              model = pkgs.my-sd-models.machinePrimaryLLMs.barliman.hermes;
              base_url = lemonadeUrl;
            }
          ];
          model = inklingModel;
          terminal = {
            backend = "ssh";
            ssh_host = "127.0.0.1";
            ssh_user = osConfig.services.agent-worker.user;
            ssh_key = agentWorkerKey;
            cwd = osConfig.services.agent-worker.home;
          };
          approvals.mode = "off";
          # Explicit, so toolsets added by future Hermes updates stay off; no
          # web, browser or vision on purpose (see above).
          platform_toolsets.cli = [
            "terminal"
            "file"
            "code_execution"
            "todo"
            "skills"
            "git_publish"
          ];
          plugins.enabled = [ "git-publish" ];
          tools.tool_search.enabled = "off";
          skills.external_dirs = [
            config.services.hermes-build-team.skillsDir
            # Nix-owned skills in the shared ~/.hermes (e.g. the pebble-scout
            # skill), exposed here so the lab profile loads them: skills in
            # external_dirs are not on the lab's own discovery path.
            "${hermesHome}/skills/media"
          ];
          agent.local_stream_stale_timeout = cardStaleTimeout;
          compression = cardCompression;
          agent.run_budget_seconds = 28800;
        };
    hermesHomeFiles."profiles/lab/profile.yaml" =
      (pkgs.formats.yaml { }).generate "hermes-lab-profile.yaml"
        {
          display_name = "Lavinia the Lab Hand"; # only a label: everything else uses "lab"
          description = "Offline coder for the limited-access projects, with local models only and no web. Every card that touches their code or data goes here.";
          description_auto = false;
        };

    hermesHomeFiles."profiles/lab/SOUL.md" =
      builtins.replaceStrings
        [ "@hermesProjectsRoot@" "@limitedRepos@" "@scopeRule@" ]
        [
          hermesProjectsRoot
          (lib.concatStringsSep "\n" (
            lib.mapAttrsToList (
              name: repo: "- ${name}, at ${hermesProjectsRoot}/${name}: ${repo.limited}"
            ) limitedRepos
          ))
          config.services.hermes-build-team.scopeRule
        ]
        (builtins.readFile ./lab.SOUL.md);
  };
}
