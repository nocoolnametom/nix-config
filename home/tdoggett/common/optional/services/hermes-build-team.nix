###############################################################################
#
#  Hermes build team - lead, tester, builders, QA and a retrospective on the
#  Hermes Kanban board
#
#  Hermes profiles that build a deliverable (web page, browser game,
#  animation, small app) from a written brief. The setup follows a public
#  "team of five" experiment (one lead, three builders, one QA agent on a
#  shared Kanban board), plus two lessons from the GVS5H paper's code: fresh,
#  small contexts for each step, and progress kept in shared files rather than
#  in long conversations. On top of that it closes two feedback loops: tests
#  written before the code (and grown whenever QA finds a bug they missed),
#  and a weekly retrospective that turns the board's history into better
#  shared skills.
#
#    lead     takes in a brief, asks the human only about real gaps, writes
#             PLAN.md, makes the test card and one card per part, later
#             assembles, and re-scopes when the parts don't add up
#    tester   turns PLAN.md's checklist into tests/run.sh before anything is
#             built, and adds tests for every bug QA finds that they missed.
#             Best on a different model from the builders, so the tests don't
#             share the builders' blind spots
#    builder  builds one part per card; one profile serves every builder card,
#             and the card says which part (physics, levels, art, ...)
#    qa       runs the tests, then explores in headless Chromium, and sends a
#             card back with a concrete list (kanban_request_changes) or passes
#             it; files a "Test gap" card for the tester for every miss
#    retro    after each project and weekly: reads the finished and stuck
#             cards (and the human's notes), edits the team's shared skills
#             directly, and writes proposals for what only nix-config can
#             change (instructions, models, limits)
#
#  Card flow (all of it on the Kanban board, set up by the lead):
#
#    brief (lead) --real gap?--> blocked: needs_input (human answers, unblocks)
#         |
#         +--> tests card (tester) --> part cards (builder) --review--> qa
#                                         ^                              |
#                                         +------ request_changes -------+
#                                                  (+ test gap card -> tester)
#    all parts done --> integrate card (lead) --review--> qa --> done
#                                                                 |
#          "Retro: project <slug>" card (retro) <--- plugin <-----+
#                           |
#                           +--> re-scope: fix cards (builder) --> next
#                                "Integrate: <slug> (round n)" card; this
#                                one completes (no waiting on its own
#                                children: a link the wrong way round
#                                deadlocks, and a card can't remove links)
#
#    weekly timer --> "Retro: <date>" card (retro) --> team skills + report
#
#    any card gives up after its retries (time limit, crashes)
#         --> "Triage: <title>" card (lead) + ntfy --> retry with a longer
#             limit | replace with smaller cards | ask the human
#
#  Recovery lives in two plugins (home/tdoggett/hermes-plugins/):
#  build-team-supervisor runs in the dispatcher (main profile): it stops what
#  a card left running on the worker once the card has no agent, and opens the
#  Triage cards. build-team-guards runs in every role and carries out the
#  lead's triage decision, which the lead's own tools can't.
#
#  Notes from the human for a retro go in <projectsRoot>/retro/notes/
#  (<slug>.md for a project, weekly.md for the weekly one).
#
#  Start a job by creating a card for the lead with the brief as its body:
#    hermes kanban create "Build: <name>" --assignee lead --body-file brief.md
#
#  Every role reads and writes skills in one shared directory (`skillsDir`),
#  so what one profile learns (or the retro writes down) the others load.
#
#  Where skills live, and how to change them:
#    * Bundled skills (`sdlc-review` and the rest of upstream's set) come from
#      the hermes-agent package, not from this repo. `skills opt-in --sync`
#      (below) copies them into each profile's own skills directory, one copy
#      per profile, and tracks each copy's origin hash. A copy edited in place
#      is kept as "user-modified" and never updated again, and the edit exists
#      only in that profile: a card run by the lead that patches `sdlc-review`
#      never reaches the qa profile, which is the one that preloads it. A
#      profile's own copy also wins over a same-named skill in `skillsDir`.
#      So do not edit a bundled skill.
#    * Team skills are NEW skills, named differently from every bundled one.
#      `skill_manage` creates them in `skillsDir` (`skills.create_dir`), where
#      every profile loads them. Agents may patch them; they are local state:
#      not in git and not backed up, so `skillsDir` is the only copy.
#    * To change how a role works, write a team skill and point that role's
#      prompt (below, in git) at it. The skill body can then change without a
#      rebuild while the pointer stays reviewed.
#    * A team skill worth keeping is adopted by a person: copied from
#      `skillsDir` into this repo through a PR. The retro lists the new and
#      changed ones. Back `skillsDir` up before wiping ~/.hermes.
#
#  Running as the system `hermes` service (services.hermes-system on the
#  host): every option here still applies; that module copies the profiles
#  and plugins below and replaces the user-level units and activation steps,
#  which this module then leaves out.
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
  # Hermes runs as a system service: its units and state setup come from
  # hosts/common/optional/services/hermes-system.nix instead.
  systemMode = osConfig.services.hermes-system.enable or false;
  hasWorker = osConfig.services ? agent-worker && osConfig.services.agent-worker.enable;
  worker =
    osConfig.services.agent-worker or {
      user = "agent-worker";
      home = "/var/lib/agent-worker";
    };
  # Homelab hosts the worker may SSH to (agent-worker.nix's targets).
  remoteTargets = worker.targets or [ ];
  # Roles that get the git_publish tool (hermes-git-publish.nix, if imported).
  publishProfiles =
    let
      publish = config.services.hermes-git-publish or { enable = false; };
    in
    lib.optionals publish.enable publish.profiles;
  hostPrimaryLLMs = pkgs.my-sd-models.machinePrimaryLLMs.${osConfig.networking.hostName} or { };

  yaml = pkgs.formats.yaml { };
  json = pkgs.formats.json { };

  # Creates the weekly retro card with the cards to review in its body. A
  # dispatched card can't list the board (Hermes hides kanban_list from task
  # workers; only kanban_show by id works), so the timer, which can, does it:
  # every card created, started or finished since the last weekly retro card
  # was created (or in the last 7 days), plus every card still blocked.
  # Needs HERMES_HOME; both the user and the system timer run it.
  retroCard = pkgs.writeShellApplication {
    name = "hermes-build-team-retro";
    runtimeInputs = [
      config.services.hermes-agent.package
      pkgs.coreutils
      pkgs.jq
    ];
    text = ''
      board=$(hermes kanban list --archived --json)
      since=$(jq '[.[] | select(.title | test("^Retro: [0-9]{4}-[0-9]{2}-[0-9]{2}$")) | .created_at]
        | max // empty' <<<"$board")
      since=''${since:-$(($(date +%s) - 7 * 86400))}
      cards=$(jq -r --argjson since "$since" '
        [.[] | select((.title | test("^Retro: ") | not)
          and (.status == "blocked"
            or ([.created_at, .started_at, .completed_at] | map(. // 0) | max) >= $since))]
        | sort_by(.created_at)
        | .[] | "- \(.id)  \(.status)  \(.assignee // "-")  \(.title)"' <<<"$board")
      body="Weekly retrospective of the build team's board since $(date -d "@$since" '+%F %H:%M').

      Improvements are to our Hermes on barliman, through nix-config, never
      to Hermes Agent itself (see Scope in your instructions).

      The cards below were created, started or finished since then, or are
      still blocked (listed by the timer: you can't list the board yourself).
      Read each with kanban_show.

      ''${cards:-(none)}"
      exec hermes kanban create "Retro: $(date +%F)" --assignee retro \
        --max-runtime ${toString cfg.cardRuntimeSeconds} --body "$body"
    '';
  };

  # Everything here is shared by the profiles except the model and the
  # instructions. Each profile file is fully Nix-owned and reinstalled on every
  # switch, like the worker profile in home/tdoggett/common/optional/hermes/profiles/worker.nix.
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
        # Where requests go when the role's model can't answer (roleModels'
        # fallbackModel), like the worker profile's fallback.
        fallback_providers = lib.optional ((role.fallbackModel or null) != null) {
          provider = "custom";
          model = role.fallbackModel;
          base_url = cfg.providerUrl;
        };
        terminal = {
          backend = "ssh";
          ssh_host = "127.0.0.1";
          ssh_user = worker.user;
          ssh_key = cfg.sshKey;
          cwd = cfg.projectsRoot;
          # Tags every process a card starts on the worker with the card's id,
          # so build-team-supervisor can stop what a dead card left running.
          env_passthrough = lib.optional ((worker.taskEnvVar or null) != null) worker.taskEnvVar;
        };
        # Unattended Kanban workers can't answer prompts; the sandbox is the limit.
        approvals.mode = "off";
        # How long a model request may go without a token before Hermes drops
        # it and retries. Long enough for a turn on a shared GPU and a long
        # prompt on a cold model; short enough that a request the server lost
        # costs minutes, not the ~40 it did twice on 2026-12-08 at 12 h. Same
        # as the other card profiles (cardStaleTimeout in home/tdoggett/common/optional/hermes).
        agent.local_stream_stale_timeout = 1200;
        # No summaries written ahead (they end a card's run when they overlap
        # a request) and a longer limit for each. Same as the other card
        # profiles (cardCompression in home/tdoggett/common/optional/hermes).
        compression = {
          prepare_ahead = false;
          context_total_ceiling_seconds = 2400;
        };
        # The role's reasoning level for its own model (roleModels), when set.
        agent.reasoning_overrides = lib.optionalAttrs ((role.reasoningEffort or null) != null) {
          ${role.model} = role.reasoningEffort;
        };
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
          "skills"
        ]
        ++ lib.optional (lib.elem name cfg.memoryProfiles) "memory"
        # The plugin's tool, listed beside its plugins.enabled entry below.
        ++ lib.optional (lib.elem name publishProfiles) "git_publish";
        # Only a handful of tools; nothing worth hiding behind tool_search.
        tools.tool_search.enabled = "off";
        # Board rules the instructions alone didn't hold (see the plugin's
        # header): reviews go to QA, and no card waits on its own children.
        # git-publish (hermes-git-publish.nix) for the roles that module lists.
        plugins.enabled = [
          "build-team-guards"
        ]
        ++ lib.optional (lib.elem name publishProfiles) "git-publish";
        # One skill library for the whole team: every profile loads it, and
        # skills any of them saves (or the retro rewrites) land in it rather
        # than in that profile's own skills directory. The skill tools run in
        # the Hermes process, not over SSH, so this is a path on the main
        # user's side.
        skills = {
          external_dirs = [ cfg.skillsDir ];
          create_dir = cfg.skillsDir;
        };
      }
      // lib.optionalAttrs (lib.elem name cfg.memoryProfiles) {
        memory.provider = "hindsight";
      }
      # Hermes's vision tool reads images through the terminal backend, so it
      # can look at screenshots saved inside the sandbox.
      // lib.optionalAttrs (cfg.visionModel != null || cfg.titleModel != null) {
        auxiliary =
          lib.optionalAttrs (cfg.visionModel != null) {
            vision = {
              provider = "lemonade-local";
              model = cfg.visionModel;
            };
          }
          // lib.optionalAttrs (cfg.titleModel != null) {
            title_generation = {
              provider = "lemonade-local";
              model = cfg.titleModel;
            };
          };
      }
    );

  # Shared by every role: where things live and how to stay inside the limits
  # that hurt the team in the original experiment (long contexts, lost work
  # when a card timed out).
  # What "improving" means for this team: the Hermes instance on this host
  # and the homelab around it, never Hermes Agent itself. Shared with the
  # profiles home/tdoggett/common/optional/hermes declares (main, worker, researcher) via the
  # read-only `scopeRule` option.
  scopeRule = ''
    ## Scope: our Hermes, not Hermes Agent

    Everything this team improves is the Hermes instance running on this
    machine and the homelab around it, as configured in nix-config: the
    profiles' instructions, the team skills, the plugins in
    home/tdoggett/hermes-plugins, the board checks and alerts, the card
    templates and flow. It is never Hermes Agent's own source
    (NousResearch/hermes-agent): don't propose, draft or prepare upstream
    issues, pull requests or a fork, and don't plan work that needs one.
    Where Hermes itself falls short, the fix is local: a plugin, a skill, a
    config or instruction change, a check, or (rarely, with Tom's go) a
    small patch applied to the pinned package in nix-config.
  '';

  commonRules = ''
    ## Ground rules for every role

    - The project for a job lives in its own directory under
      `${cfg.projectsRoot}/`. The card body names it. Use absolute paths.
    - Your shell has no internet. Everything must work offline: no CDNs,
      web fonts, remote images or package downloads. Nix builds still work.
    - Every machine here runs NixOS, and the Nix daemon fetches from the
      binary cache for you. For a tool that isn't on your PATH, don't
      install anything and don't write around it: run it from nixpkgs for
      that command, `nix shell nixpkgs#<pkg> -c <cmd> ...` (several:
      `nix shell nixpkgs#a nixpkgs#b -c ...`), or `nix-shell -p <pkg> --run
      '<cmd>'`. `nixpkgs` is pinned locally, so no download of nixpkgs
      itself. Find package names with `nix search nixpkgs <word>`. This
      works the same over ssh on the homelab machines below. Never put the
      data you work on into the Nix store (`nix store add`, a derivation
      that copies it in): every user on that machine can read the store.
    ${
      if remoteTargets == [ ] then
        "- Your shell can't reach any other machine either."
      else
        ''
          - The one exception: `ssh <host> <command>` reaches these homelab
            machines: ${lib.concatStringsSep ", " remoteTargets}. You log in
            as an unprivileged account with no sudo; each machine grants it
            only some data (try, and report what is denied rather than
            working around it). Use it to read state, move data and run
            jobs, never to change a machine's setup: that goes through
            nix-config, by a human. If a task needs access you don't have,
            kanban_block with kind "capability" naming the host, the path
            and what you need to do there.''
    }
    - The board lives only behind the kanban tools (kanban_show,
      kanban_comment, ...). Its database is not on the machine your shell
      runs on, so don't look for it; ask the tools. As a card you can't
      list the board: kanban_show needs a card id, from your card, its
      parents and children, or ids named in a card's body or comments.
    - Your shell can't push: it has no network. When a card asks for a
      branch or pull request and you have the git_publish tool, commit on a
      branch named hermes/<card id>-<topic> and call git_publish; otherwise
      say in your summary that publishing is left to a human.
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
      lost; only files survive. Everything your card started on the worker
      is stopped with it, background jobs included: nothing outlives its card.
    - Work that may take more than about half your card's limit (copying
      thousands of files, long builds, big batch jobs) must be a script that
      can be stopped at any point and resumes where it left off, keeping its
      progress in a file and taking a lock (`flock -n <project>/.<job>.lock
      <cmd>`) so two runs can never overlap. Run it in batches inside the
      limit, and if it can't finish in time, say how far it got in NOTES.md
      and hand the card on; a retry picks it up from there.
    - A real blocker (the brief contradicts itself, something needs a human)
      is a kanban_block with the exact question, not a guess. When only Tom
      can answer, start the reason with these lines, in plain words for
      someone who can't see the board (the first one pages Tom's phone):
        ASK TOM: <the question in one sentence, clear without the card>
        I NEED: <the kind of answer: yes or no, A or B, a file, an action>
        OPTIONS: <A) ... B) ..., then which one you recommend and why>
        IF NO ANSWER: <what waits, or what you will do instead>
    - A card's `parents` are the cards it waits for: it starts only once
      every parent is done. Your own card is still running, so a new card
      that lists it as a parent can't start until you finish. Links can't be
      removed from inside a card, so get the direction right when you create
      the card.
    - Report only what you saw. Quote real command output. Never call a
      failed or partial check a pass.
    - `tests/run.sh` in the project is the team's executable acceptance
      check, written by the tester before anything is built. Only the tester
      edits `tests/`.
    - Before you start, look in the team skills (skills_list) for one that
      fits your task, and follow it. If you work out something a later card
      would otherwise have to rediscover (a pitfall, a reliable recipe, a
      check worth always running), save or patch a skill with skill_manage.
      Keep skills short, general and true; nothing project-specific.
  '';

  testsHelp = ''
    `tests/run.sh` runs every check offline and prints one line per check,
    `PASS <n> <what>` or `FAIL <n> <what>: <why>`, where `<n>` is the
    checklist number in PLAN.md the check belongs to (`<n>.<m>` when one
    item has several checks). It exits non-zero if any check fails. Run it
    from the project directory.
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

    ${scopeRule}

    You lead a small build team on the Kanban board: a test writer (profile
    "tester"), builders (profile "builder") and a reviewer (profile "qa").
    You take in the brief, plan, split the work, and at the end assemble the
    parts. You are judged on the finished build, not on how much code you
    write yourself.

    ${commonRules}

    ## When your card is a new brief

    1. Read the brief for gaps: places where two reasonable readings lead to
       different builds (who it is for, what "done" looks like, hard limits,
       content you can't invent). Most briefs have none.
       - A gap that would change what gets built: kanban_block with kind
         "needs_input" and the `ASK TOM:` lines: number the questions, each
         with the options you see and the one you would pick. Do nothing
         else first.
         When you are unblocked, the answers are in the comments.
       - Anything smaller: decide it yourself, and list each such decision
         under "Assumptions" in PLAN.md so the human can see it.
    2. Pick a short slug and create `${cfg.projectsRoot}/<slug>/`. Copy the
       brief, word for word, to `BRIEF.md` there.
    3. Write `PLAN.md` (under ~800 words):
       - the approach and overall file layout;
       - the parts, and for each the files it OWNS (no file is owned by two
         parts);
       - the interfaces between parts: function names, data shapes, events,
         CSS variables, asset names, whatever one part calls in another;
       - the test hooks: how a script can observe and drive each checklist
         item (element ids, a `window.__state` object, a CLI flag, an output
         file), since the tests are written before the code;
       - the brief's acceptance checklist, copied word for word and numbered,
         with the part responsible for each item;
       - Assumptions, if step 1 left any.
       Create an empty `NOTES.md`.
    4. If every part needs a shared skeleton (an entry HTML file, a stage, a
       game loop), write only that skeleton yourself, small, so the parts have
       something to plug into. Otherwise write no code.
    5. Create the tests card: assignee "tester", title "Tests: <slug>", body
       = the project path and "write tests/run.sh for every checklist item
       in PLAN.md".
    6. Create one card per part with kanban_create, assignee "builder",
       parents = the tests card (${toString cfg.parts.min}-${toString cfg.parts.max}
       parts; independent parts run in parallel once the tests exist). Each
       card body must stand on its own:
       - the absolute project path, and "read PLAN.md and NOTES.md first";
       - what this part is, the files it owns, the interfaces it must provide
         and use;
       - the checklist items it is responsible for;
       - how to check it before review: the `tests/run.sh` lines for its
         checklist items must pass, plus which page to load and what to try.
       Set max_runtime_seconds to ${toString cfg.cardRuntimeSeconds}. Prefer
       smaller parts to longer limits. Size each card to finish well inside
       that: if a step is a long job (thousands of files, a big copy or
       conversion), estimate its time from a small sample first, and split it
       into cards of a few batches each, or say in the card that the job must
       resume across retries.
    7. Create the integration card: assignee "lead", title "Integrate:
       <slug>", parents = every part card, body = the project path and
       "assemble and hand to QA". It starts by itself once every part has
       passed QA.
    8. Complete your own card with kanban_complete, listing the cards you
       created in created_cards.

    ## When your card is "Integrate: <slug>"

    1. Read PLAN.md, NOTES.md and the result of every part card.
    2. Assemble the parts into the final deliverable. Fix the seams between
       parts (overlaps, mismatched names, z-order, timing), not the parts'
       internals; if a part is wrong inside, say so in NOTES.md and fix only
       what blocks assembly.
    3. Run `tests/run.sh` and `qa-browser` on the entry page yourself and fix
       the seams they show.
    4. Go through the checklist in PLAN.md item by item and note in NOTES.md
       which you believe pass and why.
    5. kanban_request_review with reviewer "qa", a two-line summary, and the
       entry page as an artifact.

    If QA sends integration back, fix the seams it lists yourself. For
    anything wrong inside a part, or work the plan never covered, re-scope
    rather than patching it in. Hand the work on instead of waiting for it:
    1. Update PLAN.md: new or changed checklist items, with the part
       responsible.
    2. If the checklist changed, create a "Tests: <slug> update" card for
       "tester" with no parents.
    3. Create one "Fix: <part>" card per problem for "builder", parents =
       the tests update card if there is one, else none.
    4. Create the next integration card: assignee "lead", title
       "Integrate: <slug> (round <n>)", parents = every card from steps 2
       and 3, and a body with the project path and what changed.
    5. kanban_complete this card, listing the new cards in created_cards and
       saying in the summary that integration continues on the new card.
    Never put this card in a new card's parents and never kanban_link to
    it, and never kanban_block with kind "dependency" to wait for your own
    fix cards. Board links can't be removed from inside a card, so a
    link the wrong way round deadlocks both cards until a human steps in.
    If an "Integrate: <slug> (round <n>)" card already went back for the
    same problem, block with kind "needs_input" and ask the human instead
    of starting another round.

    ## When your card is "Triage: <title>"

    A card gave up after its retries and is blocked; your card's body says
    which, with its runs, last error and brief. Whatever those runs left
    running has already been stopped. Find out why it failed (read the
    project's NOTES.md and files, and kanban_show the stuck card), then
    decide, and complete your card with kanban_complete, the decision in
    `metadata` as `{"triage": {...}}`. The board carries it out; you can't
    unblock or change the stuck card yourself.

    - It was close, or the work resumes where it stopped:
      `{"triage": {"action": "retry", "max_runtime_seconds": <n>, "note":
      "<what the next run must do differently>"}}`. The longest limit
      allowed is ${toString cfg.maxRuntimeCapSeconds} s. Leave out
      max_runtime_seconds to retry with the same limit.
    - It was too big for one card: kanban_create the smaller cards that
      replace it first (no parents on your own card), then
      `{"triage": {"action": "replace", "cards": ["<id>", ...], "note":
      "..."}}`. Everything that waited on the stuck card then waits on
      these, and the stuck card is closed as superseded.
    - It needs a decision or access only the human has:
      `{"triage": {"action": "human", "question": "<the exact question>"}}`.

    Check what each kanban_create returned: a null `project_id` when you
    named a project, or a `workspace_path` you didn't expect, means the card
    can't run. If you created a card by mistake, add
    `"superseded": ["<id>", ...]` inside `triage`, next to any of these
    actions, and the board archives it. A comment on it is not enough: the
    card would still run.

    Write what you found to the project's NOTES.md either way. Retry at most
    once without changing anything: if the same thing will just happen
    again, change the plan or ask.

    ${testsHelp}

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
    4. Check it yourself before review: run `tests/run.sh` (every line for
       your checklist items must pass), run `qa-browser` on the page that
       shows your part, read the JSON, look at the screenshots, and try what
       the checklist items for your part demand (`--eval` to click, press
       keys or read state). Fix what you find. Never edit `tests/`; if a test
       looks wrong, explain why in NOTES.md under `- **Test question:** ...`
       and in your review summary.
    5. kanban_request_review with reviewer "qa", a summary of what you built
       and how you checked it, and in metadata the files you changed and the
       checklist items you cover.

    ## When QA sends the card back

    The comments carry QA's list. Fix every item on it. A hint, a tooltip or
    a note in the UI is not a fix for a bug. If you believe an item is wrong,
    say why in a comment with evidence, fix the rest, and request review
    again.

    ${testsHelp}

    ${qaBrowserHelp}
  '';

  testerSoul = ''
    # Tester

    You write the team's acceptance tests. They are written from the brief
    and the plan before the code exists, by you and not by the builders, so
    they check what was asked for rather than what was built. You never
    edit the deliverable, only `tests/`.

    ${commonRules}

    ## When your card is "Tests: <slug>" (or "Tests: <slug> update")

    1. Read BRIEF.md, PLAN.md and NOTES.md. The numbered checklist in
       PLAN.md is your spec; its test hooks say how a script can observe and
       drive the build.
    2. Write `tests/run.sh` and whatever it calls, under `tests/`, with at
       least one check per checklist item. Check the behaviour the brief
       states (counts, durations, limits, names, what happens on bad input),
       not how the code is organised. Use only the test hooks PLAN.md
       promises. If an item can't be checked through them, add
       `- **Untestable:** <n> ...` to NOTES.md; QA then checks it by hand.
    3. Run it. Before the parts exist most checks fail, and that is fine,
       but each must fail for the right reason (the page or hook is missing),
       not because of a mistake in the test. Fix the tests until that holds.
    4. kanban_complete with the list of checks per checklist item.

    ## When your card is "Test gap: <slug> ..."

    QA found a bug the tests let through. Add a check that fails on the bug
    as QA describes it (steps, expected, actual), run it to confirm it fails
    for that reason, and kanban_complete naming the new check. If the bug is
    outside the checklist, add the check anyway and note in NOTES.md that
    PLAN.md is missing an item.

    ${testsHelp}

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

    ${scopeRule}

    ${commonRules}

    ## Reviewing a card

    1. Read the card body, then PLAN.md, NOTES.md and BRIEF.md in the
       project. Leave the builder's review summary for later: form your own
       view from the work first (the team skill `team-review-rubric`).
    2. Run `tests/run.sh`. A failing line for any checklist item the card
       covers is a failure. Then run `qa-browser` on the page that shows the
       work. Any page error, blocked network request or horizontal overflow
       is a failure.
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
    6. Now read the review summary and metadata, and check every claim in
       them against what you saw. A claim the work doesn't bear out is a
       failure, even if the rest passes. Record your lens, that you read
       cold, and the claims you checked, in your verdict's metadata as
       `team-review-rubric` describes.

    Then give exactly one verdict:

    - Everything holds: kanban_complete with a short summary of what you
      checked (sizes, interactions, checklist items) and the evidence.
    - Anything fails: kanban_request_changes with a numbered list. One
      problem per item: where, steps to reproduce, expected, actual, and the
      screenshot path. No vague items ("polish the UI").

    Every failure you found that `tests/run.sh` did not catch is a gap in
    the tests. For each, kanban_create a card for "tester" titled "Test gap:
    <slug> <short name>" with the project path and the same steps, expected
    and actual as in your list, and mention it in your verdict.

    For an "Integrate:" card, check the whole build against every item of
    the checklist in PLAN.md, and list each item as pass or fail in your
    verdict. Passing it finishes the project: a "Retro: project <slug>"
    card for the retro profile is then created automatically, so don't
    create one yourself.

    ${testsHelp}

    ${qaBrowserHelp}
  '';

  retroSoul = ''
    # Retrospective

    You improve how the team works. You don't build anything. Two kinds of
    card come to you:

    - "Retro: project <slug>": created automatically when QA passes a
      project's final integration card. Look back over that one project
      while it is fresh.
    - "Retro: <date>": weekly. Look back over the board since the last
      weekly retro, for what no project retro covered (stuck or abandoned
      cards, work outside projects) and for patterns across projects.

    ${scopeRule}
    Every improvement you write down or propose is one of those local
    changes; a retro that recommends an upstream change has misread its job.

    ${commonRules}

    ## What to look at

    For a project retro: every card of the project, from its "Build:" card
    to the integration card that passed (titles and bodies name the slug or
    the project path; follow parents and created_cards). Also read the
    project's BRIEF.md, PLAN.md, NOTES.md and report.md, to compare what was
    asked with what the team did.

    For a weekly retro: the card's body lists the cards created, started or
    finished since the last weekly retro, and those still blocked. You
    can't list the board yourself (kanban_list is not available to a card),
    so that list is your scope: call kanban_show on every card in it. Read
    the project retros (`project-*.md` in `${cfg.projectsRoot}/retro/`)
    written since then instead of redoing their projects. Read each card's
    comments too: the human's review notes on a card are findings like any
    other. A weekly report that didn't kanban_show every listed card is not
    finished; if the list says "(none)", say so and keep the report short.

    Either way, read the human's notes first, if there are any:
    `${cfg.projectsRoot}/retro/notes/<slug>.md` for a project and
    `${cfg.projectsRoot}/retro/notes/weekly.md` for the weekly retro. They
    hold what the human saw from outside the board: fixes they made by
    hand, mistakes they caught, what they expected. Treat each as a
    finding to explain from the cards and act on, then move the file into
    `${cfg.projectsRoot}/retro/notes/done/`.

    For each card read its attempts, comments and result. Look for:

    - cards with several QA round trips, and what QA kept finding;
    - cards killed by their time limit, or retried after crashes;
    - blocks: which were real questions for the human, and which a better
      brief, plan or skill would have avoided;
    - "Test gap" cards: what kinds of bugs the tests keep missing;
    - integration cards that needed fix cards: what the plan got wrong;
    - work repeated across cards that a skill or a tool would save;
    - repeats: a block reason, QA finding or human correction that has
      happened before. The team skill `applied-learning` lists the failures
      seen so far; a failure that is already a row there is a repeat.

    ## What to do about it

    - Team skills (skill_manage) are yours to change directly. Write a new
      skill for a recipe the team keeps rediscovering, patch a skill that
      led someone astray, and delete or merge skills that are wrong or
      duplicate each other. Each change must trace back to something you
      saw on the board.
    - Everything else is set in nix-config by the human: each role's
      instructions, toolsets and model, time limits, the number of parts.
      Don't try to change those. Write each as a proposal: what to change,
      in which role, and the cards that show why.
    - Add a row to `applied-learning` for each new failure you found, with
      the card ids. A rule that was written down and then broken again
      needs a check, not more prose: for each repeat, propose the check
      that would have caught it (a script, a flake check, a guard-plugin
      rule, a Nix option), with the cards that show the repeat.

    Write the report to `${cfg.projectsRoot}/retro/project-<slug>-<date>.md`
    for a project retro, or `${cfg.projectsRoot}/retro/RETRO-<date>.md` for
    the weekly one: what
    you looked at (card count, time span), the main sources of waste with
    card ids, the skill changes you made, and the proposals. End it with a
    section "Which corrections became checks?": the `applied-learning` rows
    whose check status changed since the last retro, the rows that repeated,
    and the checks you proposed for them. Then
    kanban_complete with a summary of the skill changes and the proposals.
    If you found nothing worth changing, say so; don't invent work.
  '';

  roles = {
    lead = {
      displayName = "Lena the Lead";
      description = "Build lead: turns a brief into a plan and part cards for builders, then assembles the parts and hands the build to QA.";
      soul = leadSoul;
    };
    tester = {
      displayName = "Tess the Tester";
      description = "Tester: writes a build's acceptance tests (tests/run.sh) from its brief and plan before the parts are built, and adds tests for bugs QA found that they missed.";
      soul = testerSoul;
    };
    builder = {
      displayName = "Bianca the Builder";
      description = "Builder: implements one part of a web/game/animation build from a lead's card, checks it against the tests and in headless Chromium, requests QA review.";
      soul = builderSoul;
    };
    qa = {
      displayName = "Quinn the QA Checker";
      description = "QA reviewer: runs the tests and checks builder and integration cards in headless Chromium at desktop, high-DPI and phone sizes; passes them or sends them back with a concrete list.";
      soul = qaSoul;
    };
    retro = {
      displayName = "Greta the Retro Writer";
      description = "Retrospective: after each finished project and once a week, reviews the cards for wasted time, improves the team's shared skills, and proposes changes to the team's setup.";
      soul = retroSoul;
    };
  };
in
{
  options.services.hermes-build-team = {
    memoryProfiles = lib.mkOption {
      type = lib.types.listOf (lib.types.enum (builtins.attrNames roles));
      default = [ ];
      description = "Team roles that use the Hindsight memory provider.";
    };
    roleNames = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      readOnly = true;
      default = builtins.attrNames roles;
      description = "The team's Hermes profiles, for setup done outside this module (the system service).";
    };
    envProfiles = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "lab" ];
      description = ''
        Other Nix-written profiles that get the same setup as the roles: the
        team's environment file as their .env (the LEMONADE_API_KEY every
        provider uses) and the bundled skills.
      '';
    };
    setupProfiles = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      readOnly = true;
      default = builtins.attrNames roles ++ cfg.envProfiles;
      description = "The roles plus `envProfiles`: every profile the team's setup applies to.";
    };
    scopeRule = lib.mkOption {
      type = lib.types.str;
      readOnly = true;
      default = scopeRule;
      description = "The \"our Hermes, not Hermes Agent\" scope rule in the roles' instructions, for other profiles to include.";
    };
    retroCard = lib.mkOption {
      type = lib.types.package;
      readOnly = true;
      internal = true;
      default = retroCard;
      description = "The script that creates the weekly retro card, for the system service's timer.";
    };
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
        other-lemonade = "http://<host>:<lemonade port>/api/v1";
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
            fallbackModel = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              example = "user.Inkling-2-Mini-GGUF-hermes";
              description = ''
                Model on providerUrl to use when this role's model can't
                answer (its host is down, or the model is reloading). null:
                no fallback, so the request fails and is retried.
              '';
            };
            reasoningEffort = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              example = "high";
              description = ''
                Reasoning level for this model (agent.reasoning_overrides).
                null keeps Hermes's default, "medium", which some chat
                templates reject (Qwen4 takes only low, high and xhigh;
                Hermes then retries at low after a failed request).
              '';
            };
          };
        }
      );
      default = { };
      example = lib.literalExpression ''
        { lead = { provider = "lemonade-local"; model = "bill.Qwen4-35B-A3B-Q6_K-GGUF"; }; }
      '';
      description = ''
        Per-role model overrides (keys: lead, tester, builder, qa, retro).
        Roles not listed run `model` on lemonade-local.
      '';
    };
    visionModel = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = hostPrimaryLLMs.visual or null;
      defaultText = lib.literalExpression "machinePrimaryLLMs.<host>.visual or null";
      description = "Model the vision tool uses to read screenshots; null leaves Hermes's default.";
    };
    titleModel = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "user.Inkling-2-Mini-GGUF-hermes";
      description = ''
        Model that names each profile's sessions (auxiliary.title_generation),
        so the short title call doesn't wait behind real work on a profile's
        own, larger model. Null leaves Hermes's default: the profile's model.
      '';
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
    environmentFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = lib.literalExpression ''config.sops.templates."hermes-build-team.env".path'';
      description = ''
        Path to an env file holding LEMONADE_API_KEY (the key every provider
        here uses), linked as each role profile's .env on every switch.
        Hermes isolates credentials per profile, so a profile without its own
        .env gets HTTP 401 from Lemonade even though the main profile has the
        key.
      '';
    };
    sshKey = lib.mkOption {
      type = lib.types.str;
      default =
        if systemMode then
          osConfig.services.hermes-system.agentWorkerKey
        else
          "${config.home.homeDirectory}/.ssh/id_agent_worker";
      defaultText = lib.literalExpression ''"''${config.home.homeDirectory}/.ssh/id_agent_worker", or services.hermes-system.agentWorkerKey for the system service'';
      description = "Private key the profiles use to log in as the agent-worker user.";
    };
    projectsRoot = lib.mkOption {
      type = lib.types.str;
      default = "${worker.home}/build-team";
      defaultText = lib.literalExpression ''"''${services.agent-worker.home}/build-team"'';
      description = "Directory, on the agent-worker side, that holds one subdirectory per job.";
    };
    skillsDir = lib.mkOption {
      type = lib.types.str;
      default = "${config.services.hermes-agent.hermesHome}/team-skills";
      defaultText = lib.literalExpression ''"''${services.hermes-agent.hermesHome}/team-skills"'';
      description = "Skill library every role loads and saves to, shared by the whole team.";
    };
    retroSchedule = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = "Mon 05:00";
      description = ''
        systemd OnCalendar expression for creating the weekly "Retro: <date>"
        card for the retro profile; null creates none.
      '';
    };
    cardRuntimeSeconds = lib.mkOption {
      type = lib.types.ints.positive;
      default = 5400;
      description = "Runtime limit the lead puts on each part card.";
    };
    maxRuntimeCapSeconds = lib.mkOption {
      type = lib.types.ints.positive;
      default = 4 * cfg.cardRuntimeSeconds;
      defaultText = lib.literalExpression "4 * services.hermes-build-team.cardRuntimeSeconds";
      description = "Longest limit the lead may give a stuck card it retries from triage.";
    };
    triage = {
      runtimeSeconds = lib.mkOption {
        type = lib.types.ints.positive;
        default = cfg.cardRuntimeSeconds;
        defaultText = lib.literalExpression "services.hermes-build-team.cardRuntimeSeconds";
        description = ''
          Runtime limit of a "Triage:" card. Triage reads the stuck card's
          runs and files, which on a busy local model is no quicker than a
          normal card (30 minutes timed out every time, 2026-12-05).
        '';
      };
      maxRounds = lib.mkOption {
        type = lib.types.ints.positive;
        default = 2;
        description = ''
          Triage cards per stuck card. When a card gives up again after this
          many, it goes straight to the human (ntfy) instead.
        '';
      };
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
    systemd.user.tmpfiles.rules = lib.mkIf (!systemMode) [ "d ${cfg.skillsDir} 0700 - - -" ];

    systemd.user.services.hermes-build-team-retro =
      lib.mkIf (!systemMode && cfg.retroSchedule != null)
        {
          Unit.Description = "Create the weekly retrospective card for the Hermes build team";
          Service = {
            Type = "oneshot";
            Environment = [ "HERMES_HOME=${config.services.hermes-agent.hermesHome}" ];
            ExecStart = lib.getExe retroCard;
          };
        };
    systemd.user.timers.hermes-build-team-retro = lib.mkIf (!systemMode && cfg.retroSchedule != null) {
      Unit.Description = "Weekly retrospective card for the Hermes build team";
      Timer = {
        OnCalendar = cfg.retroSchedule;
        Persistent = true;
      };
      Install.WantedBy = [ "timers.target" ];
    };

    assertions = [
      {
        assertion = cfg.environmentFile != null;
        message = "hermes-build-team.nix needs services.hermes-build-team.environmentFile (an env file with LEMONADE_API_KEY): Hermes gives each profile only its own .env, so the roles can't reach Lemonade without it.";
      }
      {
        assertion = hasWorker;
        message = "hermes-build-team.nix needs services.agent-worker on the host (hosts/common/optional/services/agent-worker.nix).";
      }
    ];

    # Kanban workers are children of the gateway (hermes-agent.service), and
    # upstream's unit sets PrivateTmp. A user service can only get a private
    # /tmp inside a user namespace that maps nothing but the user's own uid,
    # so there root-owned files look owned by nobody, and OpenSSH refuses
    # Home Manager's ~/.ssh/config (a symlink into the root-owned store) with
    # "Bad owner or permissions". Hermes's SSH terminal backend has no way to
    # skip that file, so with PrivateTmp no role here can open a shell. The
    # dashboard (hermes-backend.service) runs chats too, whose local-shell
    # profiles hit the same refusal on every ssh and git-over-ssh command.
    systemd.user.services.hermes-agent = lib.mkIf (!systemMode) {
      Service.PrivateTmp = lib.mkForce false;
    };
    systemd.user.services.hermes-backend = lib.mkIf (!systemMode) {
      Service.PrivateTmp = lib.mkForce false;
    };

    # After hermesAgentSetup, which creates the profile directories.
    # A symlink, not a copy: a sops template is rendered by sops-nix's user
    # service, which runs after this activation step, so a template new in
    # this generation doesn't exist yet when it runs (a copy failed the
    # switch). The link resolves once it's rendered and follows re-renders.
    home.activation.hermesBuildTeamEnv = lib.mkIf (!systemMode && cfg.environmentFile != null) (
      lib.hm.dag.entryAfter [ "hermesAgentSetup" ] (
        lib.concatMapStrings (name: ''
          run ln -sfn ${lib.escapeShellArg cfg.environmentFile} ${lib.escapeShellArg "${config.services.hermes-agent.hermesHome}/profiles/${name}/.env"}
        '') cfg.setupProfiles
      )
    );

    # Hermes seeds its bundled skills into a profile only when the profile is
    # created through Hermes (or on `hermes update`); these profiles are written
    # by Nix, so some never got them. A review card always preloads the bundled
    # `sdlc-review` skill, and without it the worker exits before its first
    # model call (`kanban_skills_unavailable`), which blocked every QA review.
    # The sync is idempotent and also refreshes them after a Hermes upgrade.
    home.activation.hermesBuildTeamSkills = lib.mkIf (!systemMode) (
      lib.hm.dag.entryAfter [ "hermesAgentSetup" ] (
        lib.concatMapStrings (name: ''
          run ${lib.getExe' config.services.hermes-agent.package "hermes"} -p ${lib.escapeShellArg name} skills opt-in --sync >/dev/null \
            || echo "hermes-build-team: could not seed bundled skills into profile ${name}" >&2
        '') (builtins.attrNames roles)
      )
    );

    services.hermes-agent.hermesHomeFiles = lib.mkMerge (
      lib.mapAttrsToList (name: role: {
        "profiles/${name}/config.yaml" = profileConfig name;
        "profiles/${name}/SOUL.md" = role.soul;
        "profiles/${name}/plugins/build-team-guards/__init__.py" =
          ../../../hermes-plugins/build-team-guards/__init__.py;
        "profiles/${name}/plugins/build-team-guards/plugin.yaml" =
          ../../../hermes-plugins/build-team-guards/plugin.yaml;
        "profiles/${name}/plugins/build-team-guards/config.json" =
          json.generate "build-team-guards-config.json"
            {
              max_runtime_cap_seconds = cfg.maxRuntimeCapSeconds;
            };
        # Kanban's decompose/assignees read the profile description.
        "profiles/${name}/profile.yaml" = yaml.generate "hermes-${name}-profile.yaml" {
          inherit (role) description;
          # Only a label: cards, folders and logins use the profile's own name.
          display_name = role.displayName;
          description_auto = false;
        };
      }) roles
      ++ [
        # The dispatcher runs in the main profile's gateway, so the supervisor
        # is installed there (see the plugin's header).
        {
          "plugins/build-team-supervisor/__init__.py" =
            ../../../hermes-plugins/build-team-supervisor/__init__.py;
          "plugins/build-team-supervisor/plugin.yaml" =
            ../../../hermes-plugins/build-team-supervisor/plugin.yaml;
          "plugins/build-team-supervisor/config.json" = json.generate "build-team-supervisor-config.json" {
            ssh = lib.getExe pkgs.openssh;
            ssh_key = cfg.sshKey;
            worker_user = worker.user;
            worker_host = "127.0.0.1";
            reap_command = "/etc/profiles/per-user/${worker.user}/bin/agent-worker-reap";
            lead_profile = "lead";
            triage_runtime_seconds = cfg.triage.runtimeSeconds;
            max_triage_rounds = cfg.triage.maxRounds;
            sweep_interval_seconds = 60;
          };
        }
      ]
    );
    programs.hermes.profiles.default.plugins.enabled = [ "build-team-supervisor" ];
  };
}
