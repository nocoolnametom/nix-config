# The "main" Hermes profile (its SOUL is main.SOUL.md beside this file).
# Shared values come from ../default.nix as the `hermes` module argument.
{
  pkgs,
  lib,
  config,
  inputs,
  hermes,
  ...
}:
let
  inherit (hermes)
    hermesHome
    hermesProjectsRoot
    limitedRepos
    ;
in
{
  services.hermes-agent = {
    # The main profile: Tom's homelab assistant and the foreman between him
    # and the build team. The first paragraph is upstream's default SOUL.
    hermesHomeFiles."SOUL.md" =
      builtins.replaceStrings
        [ "@hermesProjectsRoot@" "@limitedRepos@" "@scopeRule@" ]
        [
          hermesProjectsRoot
          (lib.concatStringsSep "; " (lib.mapAttrsToList (_: repo: repo.description) limitedRepos))
          config.services.hermes-build-team.scopeRule
        ]
        (builtins.readFile ./main.SOUL.md);

    # How to turn an open-ended request into a brief Tom approves with "go"
    # (the SOUL's "open problem" paragraph points here). Without it, Hermes
    # answered such requests with a design and a list of questions, and
    # never reached a plan. Declared, so every rebuild restores this copy.
    hermesHomeFiles."skills/productivity/problem-intake/SKILL.md" =
      inputs.private-ai-sources.skills.problem-intake + "/SKILL.md";

    # ask_profile: a quick question to another profile, answered in the same
    # turn (see the plugin's header). Only main has it, and only the profiles
    # named here can be asked: never mail or ring, which read text from outside,
    # nor lab, whose answers could carry limited-access data into a profile
    # with web tools.
    hermesHomeFiles."plugins/ask-profile/__init__.py" =
      ../../../../hermes-plugins/ask-profile/__init__.py;
    hermesHomeFiles."plugins/ask-profile/plugin.yaml" =
      ../../../../hermes-plugins/ask-profile/plugin.yaml;
    hermesHomeFiles."plugins/ask-profile/config.json" =
      (pkgs.formats.json { }).generate "ask-profile-config.json"
        {
          command = lib.getExe' config.services.hermes-agent.package "hermes";
          hermes_home = hermesHome;
          targets.researcher = "looks things up on the web and in the repos and checks claims, with sources";
          timeout_seconds = 600;
          log = "${hermesHome}/logs/ask-profile.jsonl";
        };
  };
}
