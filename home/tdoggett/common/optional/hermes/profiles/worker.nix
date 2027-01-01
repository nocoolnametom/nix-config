# The "worker" Hermes profile (its SOUL is worker.SOUL.md beside this file).
# Shared values come from ../default.nix as the `hermes` module argument.
#
{
  pkgs,
  lib,
  config,
  osConfig,
  inputs,
  hermes,
  ...
}:
let
  inherit (hermes)
    cardStaleTimeout
    lemonadeUrl
    hindsightEnabled
    agentWorkerKey
    workerModel
    ;
in
{
  services.hermes-agent = {
    # The "worker" profile (PLAN.md, Phase 1): the coding agent. Unlike the
    # main config.yaml, this one is fully Nix-owned - reinstalled on every
    # switch - because its sandbox settings must not drift.
    #
    # Its tools run over SSH as agent-worker (hosts/common/optional/services/
    # agent-worker.nix), so YOLO mode is on *inside* that box: the limits are
    # that user's missing permissions and credentials, not approval prompts.
    #
    # Needs ~/.ssh/id_agent_worker (made by hand), whose public half goes in
    # hosts/common/users/<user>/agent-worker-keys/barliman.pub.
    hermesHomeFiles."profiles/worker/config.yaml" =
      (pkgs.formats.yaml { }).generate "hermes-worker-config.yaml"
        {
          providers = {
            ollama-local = {
              api = lemonadeUrl;
              key_env = "LEMONADE_API_KEY";
            };
            lemonade-local = {
              api = lemonadeUrl;
              key_env = "LEMONADE_API_KEY";
              # No `extra_body.lora` since 2026-12-27, so the Hermes Agent LoRA
              # that bill's Qwen4 has loaded stays off. llama.cpp never puts
              # requests with and without an adapter in one batch, and the kind
              # already generating keeps going first: beside the comic job the
              # worker's requests sat unstarted until Hermes gave up after 20
              # minutes (over 5 hours lost Dec 21-27). To turn it on again, on a
              # server that takes turns:
              #   extra_body.lora = [ { id = 0; scale = 1.0; } ];
            };
          };
          # Fallback to barliman's local lemonade if bill is unavailable
          fallback_providers = [
            {
              provider = "custom";
              model = pkgs.my-sd-models.machinePrimaryLLMs.barliman.hermes;
              base_url = lemonadeUrl;
            }
          ];
          model = workerModel;
          terminal = {
            backend = "ssh";
            ssh_host = "127.0.0.1";
            ssh_user = osConfig.services.agent-worker.user;
            ssh_key = agentWorkerKey;
            # Hermes's ssh backend always starts in terminal.cwd: the
            # dispatcher's per-card TERMINAL_CWD is dropped by the
            # one-gateway runtime and never reaches ssh sessions. Until
            # 2026-12-19 this pointed at a shared clone, so every card's
            # relative paths landed in that one clone; unset, it fell back to
            # `~`, where `nix-config/...` still found that clone. An empty
            # directory makes a relative path fail instead, and its README
            # says to use the card's workspace by absolute path. On a card,
            # the extra-work-budget plugin fills in the card's workspace as
            # the terminal's workdir (and anchors relative file-tool paths
            # there), so this placeholder is only reached outside cards.
            cwd = "${osConfig.services.agent-worker.home}/no-card-workspace";
          };
          approvals.mode = "off";
          memory.provider = if hindsightEnabled then "hindsight" else "";

          # The worker remains the strict sandbox for coding tasks, but the
          # barliman Hermes config is also used for general research and page
          # understanding, so we intentionally allow the built-in web, browser,
          # and vision tools here. They are still constrained to the local
          # Hermes process and not to the SSH sandbox.
          #
          # The earlier security rationale still applies to any agent profile that
          # runs code or shell tools: those remain on the SSH-backed worker. The
          # point of this change is to let a human-directed model inspect web
          # pages, read linked images, and reason over their content using the
          # tools Hermes already exposes.
          #
          # An explicit allow-list keeps toolsets added by future Hermes updates
          # from sneaking in unexpectedly.
          platform_toolsets.cli = [
            "terminal"
            "file"
            "code_execution"
            "todo"
            "web"
            "browser"
            "vision"
            # skills_list / skill_view, so it can read the team skills below
            # (without it, skills.external_dirs is never used).
            "skills"
            # git_publish (hermes-git-publish.nix): push a hermes/* branch, open a PR;
            # also git_test_deploy, which tries a branch on testing-<host>.
            "git_publish"
            # fix_done, from the plugin below. An enabled plugin's tools show up
            # even when not listed; listed anyway, so this list stays complete.
            "extra_work_budget"
          ]
          ++ lib.optional hindsightEnabled "memory";

          # Bounds the work after the fix (home/tdoggett/hermes-plugins/
          # extra-work-budget): once the worker calls fix_done, 25 more tool
          # calls with reminders of the original task, edits to unrelated files
          # refused; without fix_done, 60 calls after the first passing Nix check
          # following an edit; and the fixing itself is capped at 150 calls (T7
          # spent 3 h there). T6 (2026-10-13) went from 100 min / 104 calls to
          # 33 min / 32 calls with it.
          plugins.enabled = [
            "extra-work-budget"
            "git-publish"
            "herald-push"
            "next-prompt"
          ];
          # Hermes hides plugin tools behind its tool_search bridge, so the
          # first fix_done call failed with "does not exist". With ~8 tools
          # there's nothing worth deferring.
          tools.tool_search.enabled = "off";

          # Load the team skills the build team maintains (conventions, safety
          # gates, deploy readback), read-only: its own new skills stay in its
          # own skills directory. This file is Nix-owned, so extraSkillDirs
          # can't add it.
          skills.external_dirs = [ config.services.hermes-build-team.skillsDir ];

          # How long a request may go without a token before Hermes gives up
          # and retries (cardStaleTimeout, shared with lab and researcher).
          agent.local_stream_stale_timeout = cardStaleTimeout;
          # bill's Qwen4 rejects reasoning_effort=medium, Hermes's default (400;
          # supported: low, high, xhigh). "high" is Unsloth's default for the
          # model; use "low" if it is too slow. Without bill the worker runs on
          # Inkling, which keeps the default.
          agent.reasoning_overrides = lib.optionalAttrs (lib.hasPrefix "bill." workerModel.default) {
            ${workerModel.default} = "high";
          };
          # Last-resort backstop under that deadline: at 80% of 8 h Hermes tells the
          # worker to stop and deliver, and past it a model request gets no more
          # time than is left. It counts GPU waits too, so it sits well above what
          # the extra-work-budget plugin's tool-call caps normally allow.
          agent.run_budget_seconds = 28800;

          # How long one compaction may take in total before Hermes gives up on
          # it. This changes neither how often compaction happens nor what it
          # keeps; only the time allowed. The default 600 s is too short here:
          # after a cache miss, re-reading ~98k tokens takes ~200 s on Inkling,
          # then the summary decodes at 7-12 tok/s (far slower when both slots
          # are busy). t_98629718 crashed on 2026-12-19 with "Context
          # compression timed out". The no-progress limit
          # (context_timeout_seconds) stays at its default, so a stuck
          # compaction still fails early.
          compression.context_total_ceiling_seconds = 2400;
        };

    # Each rule below answers a failure seen in the PLAN.md evaluation runs
    # (T1-T4 and T2 runs 3-4, 2026-10-12); keep the wording concrete.
    hermesHomeFiles."profiles/worker/plugins/extra-work-budget/__init__.py" =
      ../../../../hermes-plugins/extra-work-budget/__init__.py;
    hermesHomeFiles."profiles/worker/plugins/extra-work-budget/plugin.yaml" =
      ../../../../hermes-plugins/extra-work-budget/plugin.yaml;

    # herald-push plugin: end-to-end encrypted notifications for the Herald app
    # Fetched from github:Giton22/hermes-herald-push via flake input
    hermesHomeFiles."profiles/worker/plugins/herald-push/__init__.py" = builtins.readFile (
      inputs.hermes-herald-push + "/__init__.py"
    );
    hermesHomeFiles."profiles/worker/plugins/herald-push/plugin.yaml" = builtins.readFile (
      inputs.hermes-herald-push + "/plugin.yaml"
    );
    hermesHomeFiles."profiles/worker/plugins/herald-push/herald_push/__init__.py" = builtins.readFile (
      inputs.hermes-herald-push + "/herald_push/__init__.py"
    );
    hermesHomeFiles."profiles/worker/plugins/herald-push/herald_push/commands.py" = builtins.readFile (
      inputs.hermes-herald-push + "/herald_push/commands.py"
    );
    hermesHomeFiles."profiles/worker/plugins/herald-push/herald_push/cron.py" = builtins.readFile (
      inputs.hermes-herald-push + "/herald_push/cron.py"
    );
    hermesHomeFiles."profiles/worker/plugins/herald-push/herald_push/crypto.py" = builtins.readFile (
      inputs.hermes-herald-push + "/herald_push/crypto.py"
    );
    hermesHomeFiles."profiles/worker/plugins/herald-push/herald_push/phone.py" = builtins.readFile (
      inputs.hermes-herald-push + "/herald_push/phone.py"
    );
    hermesHomeFiles."profiles/worker/plugins/herald-push/herald_push/plugin.py" = builtins.readFile (
      inputs.hermes-herald-push + "/herald_push/plugin.py"
    );
    hermesHomeFiles."profiles/worker/plugins/herald-push/herald_push/push.py" = builtins.readFile (
      inputs.hermes-herald-push + "/herald_push/push.py"
    );
    hermesHomeFiles."profiles/worker/plugins/herald-push/herald_push/store.py" = builtins.readFile (
      inputs.hermes-herald-push + "/herald_push/store.py"
    );
    hermesHomeFiles."profiles/worker/plugins/herald-push/herald_push/watcher.py" = builtins.readFile (
      inputs.hermes-herald-push + "/herald_push/watcher.py"
    );

    # next-prompt plugin: AI-generated follow-up prompt suggestions
    # Fetched from github:soymarketing/hermes-plugin-next-prompt via flake input
    hermesHomeFiles."profiles/worker/plugins/next-prompt/__init__.py" = builtins.readFile (
      inputs.hermes-plugin-next-prompt + "/__init__.py"
    );
    hermesHomeFiles."profiles/worker/plugins/next-prompt/plugin.yaml" = builtins.readFile (
      inputs.hermes-plugin-next-prompt + "/plugin.yaml"
    );
    hermesHomeFiles."profiles/worker/plugins/next-prompt/store.py" = builtins.readFile (
      inputs.hermes-plugin-next-prompt + "/store.py"
    );
    hermesHomeFiles."profiles/worker/plugins/next-prompt/dashboard/manifest.json" = builtins.readFile (
      inputs.hermes-plugin-next-prompt + "/dashboard/manifest.json"
    );
    hermesHomeFiles."profiles/worker/plugins/next-prompt/dashboard/plugin_api.py" = builtins.readFile (
      inputs.hermes-plugin-next-prompt + "/dashboard/plugin_api.py"
    );
    hermesHomeFiles."profiles/worker/plugins/next-prompt/desktop/plugin.js" = builtins.readFile (
      inputs.hermes-plugin-next-prompt + "/desktop/plugin.js"
    );

    # claude-subscription-directsdk plugin: Direct SDK access to Claude API
    # Fetched from github:NousResearch/hermes-official-plugins via flake input
    # For worker profile
    hermesHomeFiles."profiles/worker/plugins/claude-subscription-directsdk/__init__.py" =
      builtins.readFile
        (inputs.hermes-official-plugins + "/claude-subscription-directsdk/__init__.py");
    hermesHomeFiles."profiles/worker/plugins/claude-subscription-directsdk/plugin.yaml" =
      builtins.readFile
        (inputs.hermes-official-plugins + "/claude-subscription-directsdk/plugin.yaml");
    hermesHomeFiles."profiles/worker/plugins/claude-subscription-directsdk/admission.py" =
      builtins.readFile
        (inputs.hermes-official-plugins + "/claude-subscription-directsdk/admission.py");
    hermesHomeFiles."profiles/worker/plugins/claude-subscription-directsdk/concurrency.py" =
      builtins.readFile
        (inputs.hermes-official-plugins + "/claude-subscription-directsdk/concurrency.py");
    hermesHomeFiles."profiles/worker/plugins/claude-subscription-directsdk/directsdk.py" =
      builtins.readFile
        (inputs.hermes-official-plugins + "/claude-subscription-directsdk/directsdk.py");
    hermesHomeFiles."profiles/worker/plugins/claude-subscription-directsdk/directsdk_setup.py" =
      builtins.readFile
        (inputs.hermes-official-plugins + "/claude-subscription-directsdk/directsdk_setup.py");
    hermesHomeFiles."profiles/worker/plugins/claude-subscription-directsdk/extra_usage.py" =
      builtins.readFile
        (inputs.hermes-official-plugins + "/claude-subscription-directsdk/extra_usage.py");
    hermesHomeFiles."profiles/worker/plugins/claude-subscription-directsdk/inert_mcp.py" =
      builtins.readFile
        (inputs.hermes-official-plugins + "/claude-subscription-directsdk/inert_mcp.py");
    hermesHomeFiles."profiles/worker/plugins/claude-subscription-directsdk/model_catalog.py" =
      builtins.readFile
        (inputs.hermes-official-plugins + "/claude-subscription-directsdk/model_catalog.py");
    hermesHomeFiles."profiles/worker/plugins/claude-subscription-directsdk/process_tree.py" =
      builtins.readFile
        (inputs.hermes-official-plugins + "/claude-subscription-directsdk/process_tree.py");

    hermesHomeFiles."profiles/worker/profile.yaml" =
      (pkgs.formats.yaml { }).generate "hermes-worker-profile.yaml"
        {
          display_name = "Camille the Coder"; # only a label: everything else uses "worker"
          description = "Coder: implements, reviews, tests and opens pull requests for changes to code and Nix in the owner's repos. Not for limited-access projects.";
          description_auto = false;
        };

    hermesHomeFiles."profiles/worker/SOUL.md" =
      builtins.replaceStrings [ "@scopeRule@" ] [ config.services.hermes-build-team.scopeRule ]
        (builtins.readFile ./worker.SOUL.md);
  };
}
