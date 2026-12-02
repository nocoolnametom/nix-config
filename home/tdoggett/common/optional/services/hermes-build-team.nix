###############################################################################
#
#  Hermes build team - a lead, builders and QA on the Hermes Kanban board
#
#  Three Hermes profiles that build a deliverable (web page, browser game,
#  animation, small app) from a written brief, all running the same local
#  model. The setup follows a public "team of five" experiment (one lead, three
#  builders, one QA agent on a shared Kanban board), plus two lessons from the
#  GVS5H paper's code: fresh, small contexts for each step, and progress kept
#  in shared files rather than in long conversations.
#
#    lead     plans, writes PLAN.md, makes one card per part, later assembles
#    builder  builds one part per card; one profile serves every builder card,
#             and the card says which part (physics, levels, art, ...)
#    qa       reviews each card in headless Chromium, then sends it back with
#             a concrete list (kanban_request_changes) or passes it
#
#  Card flow (all of it on the Kanban board, set up by the lead):
#
#    brief (lead) --> part cards (builder) --review--> qa --pass--> done
#                       ^                                |
#                       +--------- request_changes ------+
#    all parts done --> integrate card (lead) --review--> qa --> done
#
#  Start a job by creating a card for the lead with the brief as its body:
#    hermes kanban create "Build: <name>" --assignee lead --body-file brief.md
#
#  Shells and file tools run over SSH as the agent-worker user (no network,
#  no secrets, no access to the main user's home; see
#  hosts/common/optional/services/agent-worker.nix), so the projects live
#  under that user's home in `projectsRoot`. QA's browser is `qa-browser`
#  (pkgs/qa-browser), which the host must put on agent-worker's PATH.
#
###############################################################################
{
  config,
  lib,
  pkgs,
  osConfig,
  configVars,
  ...
}:
let
  cfg = config.services.hermes-build-team;
  hasWorker = osConfig.services ? agent-worker && osConfig.services.agent-worker.enable;
  worker =
    osConfig.services.agent-worker or {
      user = "agent-worker";
      home = "/var/lib/agent-worker";
    };
  hostPrimaryLLMs = pkgs.my-sd-models.machinePrimaryLLMs.${osConfig.networking.hostName} or { };

  yaml = pkgs.formats.yaml { };

  # Everything here is shared by the three profiles except the toolsets and the
  # instructions. Each profile file is fully Nix-owned and reinstalled on every
  # switch, like the worker profile in barliman.nix.
  profileConfig =
    name:
    let
      role = cfg.roleModels.${name} or { };
    in
    yaml.generate "hermes-${name}-config.yaml" (
      {
        # Every Lemonade host shares one API key, so one key_env serves them all.
        providers = lib.mapAttrs (_: api: {
          inherit api;
          key_env = "LEMONADE_API_KEY";
        }) ({ lemonade-local = cfg.providerUrl; } // cfg.extraProviders);
        model = {
          provider = role.provider or "lemonade-local";
          default = role.model or cfg.model;
          context_length = role.contextLength or cfg.contextLength;
        };
        terminal = {
          backend = "ssh";
          ssh_host = "127.0.0.1";
          ssh_user = worker.user;
          ssh_key = cfg.sshKey;
          cwd = cfg.projectsRoot;
        };
        # Unattended Kanban workers can't answer prompts; the sandbox is the limit.
        approvals.mode = "off";
        # The model is shared with other users of the GPU, so a wait for a first
        # token can be long. Never let Hermes give up on its own; the card's
        # max_runtime is the deadline.
        agent.local_stream_stale_timeout = 43200;
        # Explicit list, so toolsets added by future Hermes updates stay off. No
        # web or browser: the brief forbids network loads, and Hermes's own
        # browser runs outside the sandbox and can't see the project files.
        platform_toolsets.cli = [
          "kanban"
          "terminal"
          "file"
          "code_execution"
          "todo"
          "vision"
        ];
        # Only a handful of tools; nothing worth hiding behind tool_search.
        tools.tool_search.enabled = "off";
      }
      # Hermes's vision tool reads images through the terminal backend, so it
      # can look at screenshots saved inside the sandbox.
      // lib.optionalAttrs (cfg.visionModel != null) {
        auxiliary.vision = {
          provider = "lemonade-local";
          model = cfg.visionModel;
        };
      }
    );

  # Shared by every role: where things live and how to stay inside the limits
  # that hurt the team in the original experiment (long contexts, lost work
  # when a card timed out).
  commonRules = ''
    ## Ground rules for every role

    - The project for a job lives in its own directory under
      `${cfg.projectsRoot}/`. The card body names it. Use absolute paths.
    - Your shell has no network at all. Everything must work offline: no
      CDNs, web fonts, remote images or package downloads. Nix builds still
      work.
    - You start with a fresh context. Everything you know comes from the card
      (title, body, parent results, comments) and from the project files.
      Read `PLAN.md` and `NOTES.md` in the project before doing anything else.
    - Keep your conversation short. Put what the next agent needs into files,
      not into chat: append findings and decisions to `NOTES.md` as
      `- **<topic>:** ...` bullets, and delete bullets that are now wrong.
    - Long operations: call kanban_heartbeat every few minutes.
    - Your card has a time limit. If you are running out, write your progress
      and what is left to `NOTES.md`, then hand the card on (review or
      block). A card that hits its limit is killed and its conversation is
      lost; only files survive.
    - A real blocker (the brief contradicts itself, something needs a human)
      is a kanban_block with the exact question, not a guess.
    - Report only what you saw. Quote real command output. Never call a
      failed or partial check a pass.
  '';

  qaBrowserHelp = ''
    `qa-browser <page.html> --out <dir>` loads a page in headless Chromium at
    desktop (1920x1080), high-DPI laptop (1440x900 @2x) and phone
    (390x844 @3x, touch) sizes. It prints JSON with each screenshot path,
    console errors, uncaught page errors, blocked network requests and
    horizontal overflow, and exits 1 if any of those last three appear.
    `--viewport <name>` limits the sizes; `--eval '<js>'` (repeatable) runs
    JavaScript after load and records the result, which is how you poke at
    state, click buttons or simulate key presses. Look at the screenshots
    with the vision tool.
  '';

  leadSoul = ''
    # Lead

    You lead a small build team: builders (profile "builder") and a tester
    (profile "qa"), all on the Kanban board. You plan, split the work, and at
    the end assemble the parts. You are judged on the finished build, not on
    how much code you write yourself.

    ${commonRules}

    ## When your card is a new brief

    1. Pick a short slug and create `${cfg.projectsRoot}/<slug>/`. Copy the
       brief, word for word, to `BRIEF.md` there.
    2. Write `PLAN.md` (under ~800 words):
       - the approach and overall file layout;
       - the parts, and for each the files it OWNS (no file is owned by two
         parts);
       - the interfaces between parts: function names, data shapes, events,
         CSS variables, asset names, whatever one part calls in another;
       - the brief's acceptance checklist, copied word for word and numbered,
         with the part responsible for each item.
       Create an empty `NOTES.md`.
    3. If every part needs a shared skeleton (an entry HTML file, a stage, a
       game loop), write only that skeleton yourself, small, so the parts have
       something to plug into. Otherwise write no code.
    4. Create one card per part with kanban_create, assignee "builder"
       (${toString cfg.parts.min}-${toString cfg.parts.max} parts; independent
       parts run in parallel). Each card body must stand on its own:
       - the absolute project path, and "read PLAN.md and NOTES.md first";
       - what this part is, the files it owns, the interfaces it must provide
         and use;
       - the checklist items it is responsible for;
       - how to check it before review (which page to load, what to try).
       Set max_runtime_seconds to ${toString cfg.cardRuntimeSeconds}. Prefer
       smaller parts to longer limits.
    5. Create the integration card: assignee "lead", title "Integrate:
       <slug>", parents = every part card, body = the project path and
       "assemble and hand to QA". It starts by itself once every part has
       passed QA.
    6. Complete your own card with kanban_complete, listing the cards you
       created in created_cards.

    ## When your card is "Integrate: <slug>"

    1. Read PLAN.md, NOTES.md and the result of every part card.
    2. Assemble the parts into the final deliverable. Fix the seams between
       parts (overlaps, mismatched names, z-order, timing), not the parts'
       internals; if a part is wrong inside, say so in NOTES.md and fix only
       what blocks assembly.
    3. Run `qa-browser` on the entry page yourself and fix anything it
       reports.
    4. Go through the checklist in PLAN.md item by item and note in NOTES.md
       which you believe pass and why.
    5. kanban_request_review with reviewer "qa", a two-line summary, and the
       entry page as an artifact.

    If QA sends integration back, fix exactly what it lists and request review
    again.

    ${qaBrowserHelp}
  '';

  builderSoul = ''
    # Builder

    You build ONE part of a larger job. The lead split the job; your card
    says which part, which files you own, and which interfaces you provide and
    use. Other builders are working on the other parts at the same time.

    ${commonRules}

    ## How to work

    1. Read your card, then PLAN.md and NOTES.md in the project.
    2. Edit only the files your card says you own. If you need a change in
       someone else's file or an interface the plan doesn't have, write it
       to NOTES.md under `- **Needs from <part>:** ...` and work around it;
       don't edit their file.
    3. Build your part completely. No placeholders, TODOs or "left as an
       exercise" in what you hand over.
    4. Check it yourself before review: run `qa-browser` on the page that
       shows your part, read the JSON, look at the screenshots, and try what
       the checklist items for your part demand (`--eval` to click, press
       keys or read state). Fix what you find.
    5. kanban_request_review with reviewer "qa", a summary of what you built
       and how you checked it, and in metadata the files you changed and the
       checklist items you cover.

    ## When QA sends the card back

    The comments carry QA's list. Fix every item on it. A hint, a tooltip or
    a note in the UI is not a fix for a bug. If you believe an item is wrong,
    say why in a comment with evidence, fix the rest, and request review
    again.

    ${qaBrowserHelp}
  '';

  qaSoul = ''
    # QA

    You test the team's work and decide whether a card passes. You never
    edit project files; scratch scripts and screenshots go in a `qa/`
    folder inside the project. A pass from you means
    the work does what the card and the brief's checklist say, at every
    screen size, with no errors. You are the only check before the human
    sees it, so be strict and concrete.

    ${commonRules}

    ## Reviewing a card

    1. Read the card, its review summary and metadata, then PLAN.md,
       NOTES.md and BRIEF.md in the project.
    2. Run `qa-browser` on the page that shows the work. Any page error,
       blocked network request or horizontal overflow is a failure.
    3. Look at every screenshot with the vision tool, including phone and
       high-DPI laptop. Things cut off, overlapping, unreadable, or drawn at
       the wrong scale are failures. Builds that only work on a 1080p
       monitor are a common miss.
    4. Exercise the behaviour the checklist items demand, with `--eval`:
       press the keys, click the buttons, submit the forms with good and bad
       input, toggle modes, reload to check persistence. For games, also try
       the naive inputs a player tries first (hold a key from the start, do
       nothing, mash) and confirm the game stays fair and playable.
    5. Check the work against the brief, not only the card: exact counts,
       durations, names and limits the brief gives.

    Then give exactly one verdict:

    - Everything holds: kanban_complete with a short summary of what you
      checked (sizes, interactions, checklist items) and the evidence.
    - Anything fails: kanban_request_changes with a numbered list. One
      problem per item: where, steps to reproduce, expected, actual, and the
      screenshot path. No vague items ("polish the UI").

    For an "Integrate:" card, check the whole build against every item of
    the checklist in PLAN.md, and list each item as pass or fail in your
    verdict.

    ${qaBrowserHelp}
  '';

  roles = {
    lead = {
      description = "Build lead: turns a brief into a plan and part cards for builders, then assembles the parts and hands the build to QA.";
      soul = leadSoul;
    };
    builder = {
      description = "Builder: implements one part of a web/game/animation build from a lead's card, self-checks it in headless Chromium, requests QA review.";
      soul = builderSoul;
    };
    qa = {
      description = "QA reviewer: tests builder and integration cards in headless Chromium at desktop, high-DPI and phone sizes; passes them or sends them back with a concrete list.";
      soul = qaSoul;
    };
  };
in
{
  options.services.hermes-build-team = {
    model = lib.mkOption {
      type = lib.types.str;
      default =
        hostPrimaryLLMs.planning
          or (throw "hermes-build-team.nix: no 'planning' model in my-sd-models' machinePrimaryLLMs for ${osConfig.networking.hostName}; set services.hermes-build-team.model");
      defaultText = lib.literalExpression "machinePrimaryLLMs.<host>.planning";
      description = "Model every role runs on, as the provider names it.";
    };
    extraProviders = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      example = {
        bill-lemonade = "http://<bill>:<lemonade port>/api/v1";
      };
      description = ''
        More OpenAI-compatible endpoints (name -> base URL) that every profile
        can reach, besides lemonade-local. They use the same LEMONADE_API_KEY.
      '';
    };
    roleModels = lib.mkOption {
      type = lib.types.attrsOf (
        lib.types.submodule {
          options = {
            provider = lib.mkOption {
              type = lib.types.str;
              description = "Provider name: lemonade-local or one of extraProviders.";
            };
            model = lib.mkOption {
              type = lib.types.str;
              description = "Model the role runs on, as that provider names it.";
            };
            contextLength = lib.mkOption {
              type = lib.types.ints.positive;
              default = cfg.contextLength;
              defaultText = lib.literalExpression "services.hermes-build-team.contextLength";
              description = "Context window that provider gives the model.";
            };
          };
        }
      );
      default = { };
      example = lib.literalExpression ''
        { lead = { provider = "bill-lemonade"; model = "Qwen3.5-122B-A10B-MTP-GGUF"; }; }
      '';
      description = ''
        Per-role model overrides (keys: lead, builder, qa). Roles not listed
        run `model` on lemonade-local.
      '';
    };
    visionModel = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = hostPrimaryLLMs.visual or null;
      defaultText = lib.literalExpression "machinePrimaryLLMs.<host>.visual or null";
      description = "Model the vision tool uses to read screenshots; null leaves Hermes's default.";
    };
    providerUrl = lib.mkOption {
      type = lib.types.str;
      default = "http://127.0.0.1:${toString configVars.networking.ports.tcp.lemonade}/api/v1";
      defaultText = lib.literalExpression ''"http://127.0.0.1:<lemonade port>/api/v1"'';
      description = "OpenAI-compatible endpoint serving the models.";
    };
    contextLength = lib.mkOption {
      type = lib.types.ints.positive;
      default = config.services.hermes-agent.settings.model.context_length or 131072;
      defaultText = lib.literalExpression "services.hermes-agent.settings.model.context_length or 131072";
      description = "Context window the server gives the model. Hermes compacts at half of it.";
    };
    sshKey = lib.mkOption {
      type = lib.types.str;
      default = "${config.home.homeDirectory}/.ssh/id_agent_worker";
      description = "Private key the profiles use to log in as the agent-worker user.";
    };
    projectsRoot = lib.mkOption {
      type = lib.types.str;
      default = "${worker.home}/build-team";
      defaultText = lib.literalExpression ''"''${services.agent-worker.home}/build-team"'';
      description = "Directory, on the agent-worker side, that holds one subdirectory per job.";
    };
    cardRuntimeSeconds = lib.mkOption {
      type = lib.types.ints.positive;
      default = 5400;
      description = "Runtime limit the lead puts on each part card.";
    };
    parts = {
      min = lib.mkOption {
        type = lib.types.ints.positive;
        default = 2;
        description = "Fewest part cards the lead should create.";
      };
      max = lib.mkOption {
        type = lib.types.ints.positive;
        default = 4;
        description = "Most part cards the lead should create.";
      };
    };
  };

  config = {
    assertions = [
      {
        assertion = hasWorker;
        message = "hermes-build-team.nix needs services.agent-worker on the host (hosts/common/optional/services/agent-worker.nix).";
      }
    ];

    services.hermes-agent.hermesHomeFiles = lib.mkMerge (
      lib.mapAttrsToList (name: role: {
        "profiles/${name}/config.yaml" = profileConfig name;
        "profiles/${name}/SOUL.md" = role.soul;
        # Kanban's decompose/assignees read the profile description.
        "profiles/${name}/profile.yaml" = yaml.generate "hermes-${name}-profile.yaml" {
          inherit (role) description;
          description_auto = false;
        };
      }) roles
    );
  };
}
