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

  # Other people's plugins, pinned to a commit that was read before it went in:
  # they run inside Hermes, so read the diff before moving a pin.
  # hermes-memory-ui: a "Memory" tab in the dashboard with what Hindsight holds.
  memoryUiSource = pkgs.fetchFromGitHub {
    owner = "xraysight";
    repo = "hermes-memory-ui";
    rev = "e2e66b72900eb224f34ea8628f0c624444db81e8"; # 0.9.0
    hash = "sha256-/ILzQTw7VxZXIrzGQYH5XhzLELPOQB8reNVF0gFRAl8=";
  };
  # inbox: `hermes inbox` and /inbox list what is stuck, running or undelivered.
  labsPluginsSource = pkgs.fetchFromGitHub {
    owner = "NousResearch";
    repo = "hermes-labs-plugins";
    rev = "114e41d364297704c6da20bb7ca611fed70fe5d2"; # inbox 0.1.1
    hash = "sha256-RnG7c2wSN5dEICnhjN3AijwzJlgV1rJpWNCUrU0KJS4=";
  };
  # One hermesHomeFiles entry for each file. They are copied, not linked: the
  # dashboard refuses plugin files that resolve to outside the plugin's folder.
  pluginFiles =
    name: source: files:
    lib.listToAttrs (
      map (
        file:
        lib.nameValuePair "plugins/${name}/${file}" (
          pkgs.runCommand "${name}-${baseNameOf file}" { } "cp ${source}/${file} $out"
        )
      ) files
    );
in
{
  imports = [
    {
      services.hermes-agent.hermesHomeFiles =
        pluginFiles "hermes-memory-ui" memoryUiSource [
          "__init__.py"
          "plugin.yaml"
          "dashboard/manifest.json"
          "dashboard/plugin_api.py"
          "dashboard/dist/index.js"
          "dashboard/dist/style.css"
        ]
        // pluginFiles "inbox" "${labsPluginsSource}/inbox" [
          "__init__.py"
          "plugin.yaml"
          "cli.py"
          "collectors.py"
          "report.py"
        ];
    }
  ];

  services.hermes-agent = {
    # The main profile: Tom's homelab assistant and the foreman between him
    # and the build team. The first paragraph is upstream's default SOUL.
    hermesHomeFiles."SOUL.md" =
      builtins.replaceStrings
        [
          "@hermesHome@"
          "@hermesProjectsRoot@"
          "@limitedRepos@"
          "@scopeRule@"
        ]
        [
          hermesHome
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
