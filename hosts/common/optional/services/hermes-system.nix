###############################################################################
#
#  Hermes as a system service (PLAN.md, Phase 6)
#
#  Runs Hermes as its own `hermes` user (upstream's NixOS module, state in
#  /var/lib/hermes/.hermes) instead of as a Home Manager user service in the
#  owner's account. Nothing about Hermes is declared twice: its settings,
#  profiles, skills, plugins and secret templates stay where they are, in the
#  owner's Home Manager config (home/<user>/<host>.nix and
#  hermes-build-team.nix), and this module copies them into the system
#  service. It adds only what a system service needs instead of the user
#  units: its own renders of the secret templates, the activation steps, the
#  retro timer, an SSH key to reach agent-worker, git credentials, and clones
#  of the repos as Hermes projects.
#
#  `enable` is the switch. With it off (the default) this module changes
#  nothing; with it on, the Home Manager side stops its user units (it reads
#  this option through osConfig), and the system units take over the same
#  ports.
#
#  Turning it on does not move any state. The system service starts on
#  whatever is in /var/lib/hermes/.hermes until the owner runs, once:
#
#    sudo hermes-migrate-to-system
#
#  which stops Hermes, moves the old system state aside, copies
#  ~<user>/.hermes and the agent-worker key across, re-runs activation and
#  starts it again. ~<user>/.hermes is left as it was, so turning `enable`
#  off again brings the user service back on its old state (losing what
#  happened since the move).
#
#  Repos (`projects.repos`) are cloned under `projects.root`, a directory the
#  service and agent-worker (the build team's shells) both reach, so per-card
#  git worktrees work, and registered as Hermes projects. nix-config and
#  my-sd-models are fetched and pushed with short-lived tokens minted from
#  Hermes's GitHub App key (`hermes-github-token`, also git's credential
#  helper for the service user); nix-secrets is read-only, through a deploy
#  key.
#
###############################################################################
{
  config,
  lib,
  pkgs,
  inputs,
  configVars,
  configLib,
  ...
}:
let
  cfg = config.services.hermes-system;
  svc = config.services.hermes-agent;

  hmUser = config.home-manager.users.${cfg.fromUser};
  hm = hmUser.services.hermes-agent;
  team = if hmUser.services ? hermes-build-team then hmUser.services.hermes-build-team else null;

  user = svc.user;
  group = svc.group;
  hermesHome = "${svc.stateDir}/.hermes";
  hermesCommon = import (inputs.hermes-agent + /nix/moduleCommon.nix) { inherit lib; };
  hermesBin = lib.getExe' (hermesCommon.effectivePackage svc) "hermes";
  hindsightFiles = lib.filterAttrs (
    name: _:
    let
      profileConfig = builtins.match "profiles/([^/]+)/config.yaml" name;
    in
    name == "hindsight/config.json"
    || lib.hasPrefix "plugins/hindsight/" name
    || (
      lib.hasPrefix "profiles/" name
      && (lib.hasInfix "/plugins/hindsight/" name || lib.hasSuffix "/hindsight/config.json" name)
    )
    || (
      profileConfig != null
      && builtins.hasAttr "profiles/${builtins.head profileConfig}/hindsight/config.json" hm.hermesHomeFiles
    )
  ) hm.hermesHomeFiles;
  # The profiles Nix writes, without the main one.
  nixProfiles = lib.concatMap (
    name:
    let
      m = builtins.match "profiles/([^/]+)/config.yaml" name;
    in
    lib.optionals (m != null) m
  ) (builtins.attrNames hm.hermesHomeFiles);
  runAsHermes = "${pkgs.util-linux}/bin/runuser -u ${user} --";
  fromHome = config.users.users.${cfg.fromUser}.home;

  worker = config.services.agent-worker;
  hasWorker = config.services ? agent-worker && worker.enable;

  # Card scratch workspaces under projects.root instead of Hermes's home:
  # Hermes chmods its home 0700 on every start, so agent-worker (the
  # workers' shell) can't write a card's default scratch dir there and falls
  # back to its own $HOME, which concurrent cards share. Set for every
  # process that creates or resolves workspaces (gateway, dashboard, board
  # advance, the `hermes` CLI). Older cards keep their old paths, which
  # Hermes still accepts.
  scratchEnv = lib.optionalAttrs (cfg.projects.repos != { }) {
    HERMES_KANBAN_WORKSPACES_ROOT = "${cfg.projects.root}/.kanban-workspaces";
  };
  boardResume = pkgs.writeShellApplication {
    name = "hermes-board-resume";
    runtimeInputs = [
      pkgs.jq
      svc.package
    ];
    text = builtins.readFile ./hermes-board-resume.sh;
  };
  # Releases ready cards Hermes wrongly holds over a pull request link.
  boardRelease = pkgs.writeShellApplication {
    name = "hermes-board-release";
    runtimeInputs = [
      pkgs.jq
      svc.package
    ];
    text = builtins.readFile ./hermes-board-release.sh;
  };
  # Pauses board-advance's dispatch with a file deploys can't undo
  # (hermes-board-pause.sh). On the system PATH for Tom and Claude:
  # `sudo hermes-board-pause 5h "reason"`, `... off`, `... status`.
  boardPauseFile = "${cfg.stateDir}/board-pause";
  boardPause = pkgs.writeShellApplication {
    name = "hermes-board-pause";
    runtimeInputs = [ pkgs.coreutils ];
    text = ''
      export HERMES_BOARD_PAUSE_FILE=''${HERMES_BOARD_PAUSE_FILE:-${boardPauseFile}}
    ''
    + builtins.readFile ./hermes-board-pause.sh;
  };
  # Prints how many cards are running (deployHold, and model-trials on this host).
  cardsRunning = pkgs.writeShellApplication {
    name = "hermes-cards-running";
    runtimeInputs = [
      pkgs.jq
      pkgs.util-linux
    ];
    # setpriv, not runuser: runuser opens a PAM session, two
    # journal lines every minute.
    text = ''
      setpriv --reuid=${user} --regid=${group} --init-groups -- \
        env HOME=${cfg.stateDir} HERMES_HOME=${hermesHome} \
        ${lib.getExe' svc.package "hermes"} kanban list --json \
        | jq '[.[] | select(.status == "running")] | length'
    '';
  };
  scratchEnvArgs = lib.concatStringsSep " " (lib.mapAttrsToList (n: v: "${n}=${v}") scratchEnv);

  # The user's sops templates, rendered again by the system's sops-nix for
  # the service user. Both sops-nix modules derive a placeholder from the
  # secret's name alone, so the template text carries over unchanged as long
  # as the system declares the same secret names.
  templateSecrets =
    content:
    lib.filter (name: lib.hasInfix hmUser.sops.placeholder.${name} content) (
      builtins.attrNames hmUser.sops.secrets
    );
  templates = lib.filterAttrs (_: name: hmUser.sops.templates ? ${name}) (
    {
      agent = "hermes-agent.env";
      team = "hermes-build-team.env";
      boardWatch = "hermes-board-watch.env";
    }
    // lib.mapAttrs' (
      profile: name: lib.nameValuePair "profile-${profile}" name
    ) cfg.profileEnvTemplates
  );

  # The user's board watch (hermes-board-watch.nix), run here as system units.
  boardWatch =
    if hmUser.services ? hermes-board-watch && hmUser.services.hermes-board-watch.enable then
      hmUser.services.hermes-board-watch
    else
      null;
  # The user's weekly pebble-scout timer (home/tdoggett/common/optional/hermes),
  # run here as system units: same script and schedule, as the service user.
  # Keep the schedule identical to the hermes module's default.
  pebbleScoutSchedule = "Mon *-*-* 06:00:00 America/New_York";
  pebbleScoutPlan = pkgs.writeShellApplication {
    name = "pebble-scout-plan";
    runtimeInputs = [
      pkgs.bash
      pkgs.coreutils
      pkgs.gnugrep
      pkgs.gnused
      pkgs.gawk
      pkgs.jq
      svc.package
    ];
    text = builtins.readFile (inputs.private-ai-sources.skills.pebble-scout + "/pebble-scout-plan");
  };
  # Service-user dry-run entry point for the lab's SSH terminal (agent-worker):
  # a world-executable wrapper that runs the planner as the hermes service
  # user via sudo, restricted by the sudoers rule below to --dry-run forms.
  # The non-dry path (card creation) stays with the system timer alone.
  pebbleScoutPlanLab = pkgs.writeShellApplication {
    name = "pebble-scout-plan";
    runtimeInputs = [ ];
    text = ''
      if [ "$#" -eq 0 ] || [ "$1" != "--dry-run" ]; then
        echo "pebble-scout-plan: only the dry-run is exposed to the lab (no card creation)" >&2
        exit 2
      fi
      shift
      exec /run/wrappers/bin/sudo -u ${user} /etc/pebble-scout-plan-real "$@"
    '';
  };
  # The user's git_publish PR watch (hermes-git-publish.nix), run as a system unit.
  prWatch =
    let
      gp = hmUser.services.hermes-git-publish or { };
    in
    if gp.enable or false then gp.prWatch else { enable = false; };
  systemTemplateName = kind: "hermes-system/${templates.${kind}}";
  systemTemplatePath = kind: config.sops.templates.${systemTemplateName kind}.path;

  # `notify-email`, for cron scripts, when the user has it.
  userHasNotifyEmail = lib.any (p: (p.name or "") == "notify-email") hmUser.home.packages;
  smtpKeys = [
    "host"
    "port"
    "username"
    "password"
    "sendingDomain"
  ];
  notifyEmail =
    import (configLib.relativeToRoot "home/tdoggett/common/optional/services/notify-email-script.nix")
      {
        inherit pkgs lib;
        smtp = lib.genAttrs smtpKeys (key: config.sops.secrets."homelab/smtp/${key}".path);
        to = configVars.email.user;
      };

  githubRepos = lib.filterAttrs (_: r: r.access == "github-app") cfg.projects.repos;
  deployKeyRepos = lib.filterAttrs (_: r: r.access == "deploy-key") cfg.projects.repos;

  # A GitHub App installation token (valid one hour). With no argument it
  # prints the token; with `get` it is a git credential helper for
  # https://github.com (pkgs/github-app-token).
  githubToken = pkgs.writeShellScriptBin "hermes-github-token" ''
    exec ${lib.getExe pkgs.github-app-token} \
      --app-id ${lib.escapeShellArg (toString cfg.github.appId)} \
      --installation-id ${lib.escapeShellArg (toString cfg.github.installationId)} \
      --key-file ${config.sops.secrets.${cfg.github.appKeySecret}.path} "$@"
  '';

  # SSH host alias for a repo's deploy key (github.deployKeys).
  deployKeyHost = repo: "github-deploy-${lib.replaceStrings [ "/" ] [ "--" ] repo}";

  gitConfig = (pkgs.formats.gitIni { listsAsDuplicateKeys = true; }).generate "hermes-gitconfig" (
    {
      user = {
        inherit (cfg.git) name email;
      };
      init.defaultBranch = "main";
      url = lib.mapAttrs' (
        repo: _:
        lib.nameValuePair "git@${deployKeyHost repo}:${repo}" {
          insteadOf = [
            "git@github.com:${repo}"
            "ssh://git@github.com/${repo}"
          ];
        }
      ) cfg.github.deployKeys;
    }
    // lib.optionalAttrs (cfg.github.appId != null) {
      credential."https://github.com".helper = lib.getExe githubToken;
    }
  );

  # The build team's shells (agent-worker) can't download, so a flake's
  # inputs must already be in the store; the system keeps only its own
  # lock's (agent-worker.nix, system.extraDependencies). A card branch older
  # than main pins older revisions (2026-12-19: nix-secrets, every
  # `make check-*` on a PR follow-up failed). This fetches each clone's and
  # worktree's locked inputs as the service user, who has network and the
  # private repos' deploy keys. Only flake.nix and flake.lock are copied (no
  # input of this flake is a relative path). A lock done in the last 6 hours
  # is skipped; the nightly GC may delete what isn't the system's, so after
  # that it is fetched again. A lock that can't be fetched (a revision gone
  # from GitHub, a stale narHash in an abandoned card's worktree) is logged
  # and retried after the same 6 hours, without failing the unit.
  worktreeInputs = pkgs.writeShellApplication {
    name = "hermes-worktree-inputs";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.findutils
      pkgs.git
      pkgs.openssh
      config.nix.package
    ];
    text = ''
      done_dir=${cfg.stateDir}/.cache/hermes-worktree-inputs
      mkdir -p "$done_dir"
      find "$done_dir" -type f -mmin +360 -delete
      shopt -s nullglob
      for lock in ${cfg.projects.root}/*/flake.lock ${cfg.projects.root}/*/.worktrees/*/flake.lock; do
        dir=''${lock%/flake.lock}
        [ -f "$dir/flake.nix" ] || continue
        sum=$(cat "$dir/flake.nix" "$lock" | sha256sum | cut -d' ' -f1)
        [ -e "$done_dir/$sum" ] && continue
        tmp=$(mktemp -d)
        cp "$dir/flake.nix" "$lock" "$tmp/"
        if out=$(nix flake archive --no-write-lock-file "path:$tmp" 2>&1); then
          echo "hermes-worktree-inputs: $dir: inputs in the store"
        else
          echo "hermes-worktree-inputs: $dir: could not fetch its inputs: $(tail -n 3 <<<"$out")" >&2
        fi
        touch "$done_dir/$sum"
        rm -rf "$tmp"
      done
    '';
  };

  projectsSync = pkgs.writeShellApplication {
    name = "hermes-projects-sync";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.git
      pkgs.openssh
    ];
    text = ''
      export HERMES_HOME=${hermesHome}
      cd ${cfg.projects.root}
      status=0
      ${lib.concatStrings (
        lib.mapAttrsToList (name: repo: ''
          if [ -d ${name}/.git ]; then
            # The cards' worktrees and their branches are left alone, so this
            # is safe while cards run.
            if git -C ${name} fetch --prune --quiet origin; then
              echo "hermes-projects-sync: ${name}: fetched ($(git -C ${name} rev-parse --short origin/${repo.branch}))"
              # New card worktrees branch from the clone's own checkout, so it
              # follows origin: fast-forward only, and only while it is on the
              # tracked branch. Otherwise cards start on whatever that branch
              # was when the clone was made. Uncommitted edits (some cards
              # keep records in the clone) don't stop it: git keeps them, and
              # refuses, naming the files, if the new commits touch them too.
              if [ "$(git -C ${name} branch --show-current)" = ${repo.branch} ]; then
                git -C ${name} merge --ff-only --quiet origin/${repo.branch} \
                  || echo "hermes-projects-sync: ${name}: could not fast-forward ${repo.branch}" >&2
              fi
            else
              echo "hermes-projects-sync: ${name}: fetch failed" >&2
              status=1
            fi
          ${
            if repo.access == "github-app" && cfg.github.appId == null then
              ''
                else
                  echo "hermes-projects-sync: ${name}: skipped, no github.appId" >&2
              ''
            else
              # Deploy-key repos need nothing here: the service user's git
              # config routes their SSH URLs to their keys (github.deployKeys).
              ''
                elif git clone --branch ${repo.branch} ${lib.escapeShellArg repo.url} ${name}; then
                  git -C ${name} config core.sharedRepository group
                else
                  echo "hermes-projects-sync: ${name}: clone failed" >&2
                  status=1
              ''
          }
          fi
          if [ -d ${name}/.git ] && ! ${hermesBin} project show ${name} >/dev/null 2>&1; then
            ${hermesBin} project create ${lib.escapeShellArg repo.description} \
              ${cfg.projects.root}/${name} --slug ${name} >/dev/null \
              || echo "hermes-projects-sync: ${name}: could not register the Hermes project" >&2
          fi
        '') cfg.projects.repos
      )}
      PROJECTS=${lib.escapeShellArg (toString (builtins.attrNames cfg.projects.repos))} \
        PROFILES=${lib.escapeShellArg (toString nixProfiles)} \
        ${svc.package.hermesVenv}/bin/python3 ${./hermes-projects-share.py} || status=1
      exit "$status"
    '';
  };

  # `hermes` for a person's shell: the CLI as the service user, on the
  # service's state. Hermes keeps its home owner-only (it chmods it 0700 on
  # start), and running it as another user would leave that user's files in
  # the service's state, so `sudo -u` it is (wheel only; others are refused
  # by sudo). Started from the state directory, which the service user can
  # always enter, rather than the caller's. With the services' umask: a
  # `hermes kanban dispatch` run by hand creates the card's worktree, and
  # with a login shell's 022 agent-worker (group only) can't write to it.
  # Set again past sudo, which ORs in its own 022.
  hermesShared = pkgs.writeShellScript "hermes-umask" ''
    umask 0007
    exec ${hermesBin} "$@"
  '';
  cli = pkgs.writeShellScriptBin "hermes" ''
    if [ "$(id -un)" = ${user} ]; then
      exec ${hermesShared} "$@"
    fi
    cd ${svc.stateDir}/workspace 2>/dev/null || cd /
    exec /run/wrappers/bin/sudo -u ${user} env HOME=${cfg.stateDir} HERMES_HOME=${hermesHome} ${scratchEnvArgs} \
      ${hermesShared} "$@"
  '';

  migrate = pkgs.writeShellApplication {
    name = "hermes-migrate-to-system";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.findutils
      pkgs.gnugrep
      pkgs.rsync
      pkgs.systemd
      pkgs.util-linux
    ];
    text = ''
      src=${fromHome}/.hermes
      dst=${hermesHome}
      key=${cfg.agentWorkerKey}

      if [ "$(id -u)" != 0 ]; then
        echo "run as root: sudo hermes-migrate-to-system" >&2
        exit 1
      fi
      if [ ! -d "$src" ]; then
        echo "nothing to migrate: $src does not exist" >&2
        exit 1
      fi
      if [ -e "$dst/.migrated-from-user" ] && [ "''${1:-}" != --again ]; then
        echo "$dst was already migrated ($(cat "$dst/.migrated-from-user")); pass --again to copy $src over it once more" >&2
        exit 1
      fi

      cat <<EOF
      This stops Hermes and replaces the system service's state with a copy of
      the user service's:
        $src  ->  $dst
      What is in $dst now is moved aside, not deleted. $src is not changed.
      EOF
      read -r -p "Continue? [y/N] " answer
      [ "$answer" = y ] || [ "$answer" = Y ] || exit 1

      systemctl stop hermes-agent.service hermes-backend.service 2>/dev/null || true
      uid=$(id -u ${cfg.fromUser})
      runuser -u ${cfg.fromUser} -- env XDG_RUNTIME_DIR="/run/user/$uid" \
        systemctl --user stop hermes-agent.service hermes-backend.service 2>/dev/null || true

      stamp=$(date +%Y%m%d-%H%M%S)
      if [ -e "$dst" ]; then
        mv "$dst" "$dst.pre-migration-$stamp"
        echo "old system state: $dst.pre-migration-$stamp"
      fi
      rsync -a --exclude gateway.sock --exclude gateway.pid --exclude '*.lock' \
        --exclude processes.json "$src/" "$dst/"
      chown -R ${user}:${group} "$dst"
      find "$dst" -type d -exec chmod u+rwx,g+rwxs {} +
      find "$dst" -type f -exec chmod g+rw {} +
      find "$dst" -name .env -exec chmod 0640 {} +

      if [ -f ${fromHome}/.ssh/id_agent_worker ]; then
        install -d -o ${user} -g ${group} -m 0700 "$(dirname "$key")"
        install -o ${user} -g ${group} -m 0600 ${fromHome}/.ssh/id_agent_worker "$key"
      else
        echo "warning: no ${fromHome}/.ssh/id_agent_worker; the profiles can't reach agent-worker until $key exists" >&2
      fi

      echo "$stamp from $src" > "$dst/.migrated-from-user"

      # Re-links the Nix-managed files (profiles, plugins, skills, .env).
      /run/current-system/activate

      systemctl start hermes-agent.service
      systemctl start hermes-backend.service 2>/dev/null || true
      systemctl start hermes-projects-sync.service || true

      echo
      echo "Done. Files that still name the old location (check, or ignore if they're logs):"
      grep -rl --exclude-dir=logs --exclude-dir=sessions -e "$src" "$dst" 2>/dev/null | head -20 || true
    '';
  };
in
{
  imports = [ inputs.hermes-agent.nixosModules.default ];

  options.services.hermes-system = {
    enable = lib.mkEnableOption ''
      Hermes as the system `hermes` service, built from the Home Manager
      Hermes config of `fromUser`, which then stops its own user units.
      State moves only when `hermes-migrate-to-system` is run'';

    fromUser = lib.mkOption {
      type = lib.types.str;
      default = configVars.username;
      defaultText = lib.literalExpression "configVars.username";
      description = "User whose Home Manager Hermes config the service is built from.";
    };

    stateDir = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/hermes";
      readOnly = true;
      description = "Upstream's default services.hermes-agent.stateDir; HERMES_HOME is its .hermes.";
    };

    journalAccess = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = ''
        Let the service user read the systemd journal (group systemd-journal):
        what an incident triage needs to read each hop's logs. Least-privilege
        trade-off, accepted here deliberately:
          - what it becomes readable: the journal of every unit on the host,
            not just the services Hermes is asked about. There is no per-unit
            read-only mechanism in stock systemd, so the group is the only
            choice short of a wrapper script with no room for the journal it
            wraps. Journal lines can carry whatever a service logs; the service
            runs as one user on a single-user homelab host, and the journal is
            the one log source the main profile is asked to reason over.
          - what it does NOT become: no write or restart rights (journalctl
            is read-only; it grants no systemctl verb), and no access to
            service data directories (/var/lib/open-webui and friends stay
            owner-only). The wrapper alternative would need its own rule for
            every unit and still reads the same journal, so the extra work
            buys no real restriction without a write-capable tool anyway.
        Only enable where the main profile answers "why did X fail" questions.
      '';
    };

    profileEnvTemplates = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      example = {
        ring = "hermes-ring.env";
      };
      description = ''
        Profile name -> name of one of `fromUser`'s sops templates, rendered
        again for the service user and linked as that profile's .env (Hermes
        gives each profile only its own .env). For profiles outside the build
        team, which links its own.
      '';
    };

    agentWorkerKey = lib.mkOption {
      type = lib.types.str;
      default = "${cfg.stateDir}/.ssh/id_agent_worker";
      defaultText = lib.literalExpression ''"''${stateDir}/.ssh/id_agent_worker"'';
      description = ''
        The service user's key for agent-worker, the copy of the one the user
        service had (hermes-migrate-to-system puts it here). Its public half
        stays in agent-worker's dispatcherKeys.
      '';
    };

    git = {
      name = lib.mkOption {
        type = lib.types.str;
        default = "Hermes";
        description = "Commit author name for the service user.";
      };
      email = lib.mkOption {
        type = lib.types.str;
        default = "hermes@localhost";
        description = "Commit author email for the service user (the App's bot address, once known).";
      };
    };

    autoDispatch = {
      enable = lib.mkEnableOption "starting the next ready cards whenever fewer than `maxRunning` cards are running";
      maxRunning = lib.mkOption {
        type = lib.types.ints.positive;
        default = 2;
        description = ''
          How many cards may run at once. Hermes's own dispatcher also caps at
          kanban.max_in_progress and holds back under memory pressure, so this
          is the upper bound, not a promise. 1 is the old one-at-a-time board.
        '';
      };
      interval = lib.mkOption {
        type = lib.types.str;
        default = "3min";
        description = "How often the board advance checks for an idle board (systemd time span).";
      };
      resumeOnCommentFrom = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ ];
        example = [ "alice" ];
        description = ''
          Comment authors (`hermes kanban comment --author`) whose answer
          resumes a blocked card: when the newest comment since the card
          blocked is by one of them, the board advance unblocks it and the
          card runs again with the comment in view, without anyone having to
          unblock it by hand. A later comment by Hermes itself keeps the card
          blocked. Empty: blocked cards wait for `hermes kanban unblock`.
        '';
      };
    };

    deployHold = {
      enable = lib.mkEnableOption ''
        holding a comin deploy that would restart Hermes while a card is
        running: the restart kills the running cards' workers, and they start
        over. comin waits for confirmation (its deployConfirmer, "auto"); a
        timer confirms at once when the deploy leaves `units` unchanged,
        otherwise as soon as no card is running, and comin itself after
        `maxMinutes` at the latest. Needs comin (hosts/common/optional/services/comin.nix)'';
      maxMinutes = lib.mkOption {
        type = lib.types.ints.positive;
        default = 30;
        description = "The longest a deploy waits for running cards; comin deploys after this whatever the board does.";
      };
      units = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ "hermes-agent.service" ];
        description = ''
          Units whose restart interrupts a running card (the workers run in
          hermes-agent.service's cgroup). A deploy that leaves all of their
          unit files unchanged goes ahead at once; only one that would
          restart one of them waits for the board.
        '';
      };
    };

    github = {
      appId = lib.mkOption {
        type = lib.types.nullOr (lib.types.either lib.types.ints.positive lib.types.str);
        default = configVars.github.app.id or null;
        defaultText = lib.literalExpression "configVars.github.app.id or null";
        description = "Hermes's GitHub App ID; null leaves out the token helper and the App-backed clones.";
      };
      installationId = lib.mkOption {
        type = lib.types.nullOr (lib.types.either lib.types.ints.positive lib.types.str);
        default = configVars.github.app.installationId or null;
        defaultText = lib.literalExpression "configVars.github.app.installationId or null";
        description = "The App's installation on the account that owns the repos.";
      };
      appKeySecret = lib.mkOption {
        type = lib.types.str;
        default = "homelab/hermes/github-app-key";
        description = "sops key holding the App's private key (PEM).";
      };
      deployKeys = lib.mkOption {
        type = lib.types.attrsOf lib.types.str;
        default = { };
        example = {
          "owner/nix-secrets" = "homelab/hermes/nix-secrets-deploy-key";
        };
        description = ''
          Read-only deploy keys, as GitHub repo (owner/name) to the sops key
          holding its private key. GitHub accepts a deploy key for one repo
          only, so each repo's SSH URLs (git@github.com:owner/name and
          ssh://git@github.com/owner/name) are rewritten for the service user
          (git `insteadOf`) to a host alias that logs in with that repo's key.
          This covers the deploy-key clones under `projects` and Nix fetching
          private git+ssh flake inputs, e.g. for `nix eval`.
        '';
      };
    };

    projects = {
      root = lib.mkOption {
        type = lib.types.str;
        default = "/var/lib/hermes-projects";
        description = ''
          Where the repos are cloned: group `projects.group`, shared by the
          service and agent-worker, so a card's worktree is the same path for
          the dispatcher and for the shell that edits it.
        '';
      };
      group = lib.mkOption {
        type = lib.types.str;
        default = "hermes-projects";
        description = "Group owning `root`: the service user, agent-worker and `fromUser`.";
      };
      repos = lib.mkOption {
        type = lib.types.attrsOf (
          lib.types.submodule {
            options = {
              url = lib.mkOption {
                type = lib.types.str;
                description = "Clone URL: https for access = \"github-app\", ssh for \"deploy-key\".";
              };
              access = lib.mkOption {
                type = lib.types.enum [
                  "github-app"
                  "deploy-key"
                ];
                description = "How the service authenticates: App tokens (read/write), or the repo's key in github.deployKeys (read-only).";
              };
              branch = lib.mkOption {
                type = lib.types.str;
                default = "main";
                description = "Branch to check out when cloning.";
              };
              description = lib.mkOption {
                type = lib.types.str;
                description = "Human name of the Hermes project.";
              };
            };
          }
        );
        default = { };
        description = "Repos to clone under `root` (by directory name) and register as Hermes projects.";
      };
    };
  };

  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      {
        assertions = [
          {
            assertion = hmUser.services ? hermes-agent;
            message = "services.hermes-system: ${cfg.fromUser}'s Home Manager config has no services.hermes-agent to build the service from.";
          }
          {
            assertion = cfg.stateDir == svc.stateDir;
            message = "services.hermes-system assumes upstream's default services.hermes-agent.stateDir.";
          }
          {
            assertion = githubRepos == { } || cfg.github.appId != null;
            message = "services.hermes-system: repos with access = \"github-app\" need github.appId.";
          }
          {
            assertion = cfg.github.appId == null || cfg.github.installationId != null;
            message = "services.hermes-system: github.appId needs github.installationId (configVars.github.app.installationId).";
          }
          {
            assertion = deployKeyRepos == { } || cfg.github.deployKeys != { };
            message = "services.hermes-system: repos with access = \"deploy-key\" need their key in github.deployKeys.";
          }
        ];

        services.hermes-agent = {
          enable = true;
          inherit (hm)
            package
            environment
            hermesHomeFiles
            documents
            extraPlugins
            extraPythonPackages
            extraDependencyGroups
            restart
            restartSec
            backend
            ;
          # Upstream's Home Manager activation merges plugins.enabled into
          # config.yaml on every switch (modules/home-manager/hermes-config.nix);
          # pinned settings do the same here.
          settings = lib.mkMerge [
            hm.settings
            {
              plugins = {
                auto_apply = true;
                enabled = hmUser.programs.hermes.profiles.default.plugins.enabled or [ ];
              };
            }
          ];
          extraPackages = hm.extraPackages ++ lib.optional userHasNotifyEmail notifyEmail;
          # Upstream runs bare `hermes gateway`, which exits 75 ("nothing to
          # start") while any gateway serves the host. Clients start one on
          # demand when they find none (the dashboard's session relay did,
          # mid-deploy); that one runs outside the unit without the wrapper's
          # HERMES_WEBAPP_DIST, so the web app said "not built" while this
          # unit restart-looped. `run --replace` takes over from it, as
          # upstream's own container unit does.
          extraArgs = [
            "run"
            "--replace"
          ]
          ++ hm.extraArgs;
          environmentFiles = lib.optional (templates ? agent) (systemTemplatePath "agent");
          # Not upstream's CLI on PATH: Hermes chmods its home 0700 on every
          # start, so the hermes group can't read it. `cli` below runs the
          # CLI as the service user instead.
          addToSystemPackages = false;
        };

        # Managed mode off, as for the user service (home/tdoggett/common/optional/hermes): with it on,
        # every config.yaml write from the dashboard is silently refused.
        systemd.services.hermes-agent = {
          environment = {
            HERMES_MANAGED = lib.mkForce "false";
          }
          // scratchEnv
          # The ntfy adapter's enablement probe reads these from the process
          # environment, not only from .env.
          // lib.filterAttrs (name: _: lib.hasPrefix "NTFY_" name) hm.environment;
          wants = lib.optional (hm.hermesHomeFiles ? "hindsight/config.json") "hindsight.service";
          after = lib.optional (hm.hermesHomeFiles ? "hindsight/config.json") "hindsight.service";
          restartTriggers = builtins.attrValues hindsightFiles;
        };
        systemd.services.hermes-backend = lib.mkIf (svc.backend.mode != "none") {
          environment = {
            HERMES_MANAGED = lib.mkForce "false";
          }
          // scratchEnv;
          # Start after the gateway, stop before it and restart with it: the
          # dashboard starts a stray gateway of its own whenever it runs while
          # the unit's is down (see extraArgs above).
          after = [ "hermes-agent.service" ];
          wants = [ "hermes-agent.service" ];
          partOf = [ "hermes-agent.service" ];
          restartTriggers = builtins.attrValues hindsightFiles;
        };

        users.users.${cfg.fromUser}.extraGroups = [ group ];

        # Read-only journal access for incident triage; see journalAccess above.
        # `user` is the service user, not fromUser.
        users.users.${user}.extraGroups = lib.mkIf cfg.journalAccess [ "systemd-journal" ];

        # The main profile answers from the repos with `nix eval`; an allowed
        # (not trusted) user of the daemon, like agent-worker.
        nix.settings.allowed-users = [ user ];

        # Secret templates for the service user, same text as the user's.
        sops.secrets =
          lib.genAttrs (lib.concatMap (
            kind: templateSecrets hmUser.sops.templates.${templates.${kind}}.content
          ) (builtins.attrNames templates)) (_: { })
          // lib.optionalAttrs userHasNotifyEmail (
            lib.genAttrs (map (key: "homelab/smtp/${key}") smtpKeys) (_: {
              owner = user;
            })
          )
          // lib.optionalAttrs (cfg.github.appId != null) {
            ${cfg.github.appKeySecret}.owner = user;
          }
          # git_publish's Copilot review request (hermes-git-publish.nix).
          // lib.optionalAttrs (hmUser.services.hermes-git-publish.copilotReview.enable or false) {
            ${hmUser.services.hermes-git-publish.copilotReview.tokenSecret}.owner = user;
          }
          // lib.mapAttrs' (_: secret: lib.nameValuePair secret { owner = user; }) cfg.github.deployKeys;
        sops.templates = lib.mapAttrs' (
          kind: name:
          lib.nameValuePair (systemTemplateName kind) {
            inherit (hmUser.sops.templates.${name}) content;
            owner = user;
            inherit group;
            mode = "0440";
          }
        ) templates;

        systemd.tmpfiles.rules = [
          "d ${cfg.stateDir}/.ssh 0700 ${user} ${group} - -"
          "L+ ${cfg.stateDir}/.gitconfig - - - - ${gitConfig}"
        ]
        ++ lib.optional (team != null) "d ${team.skillsDir} 2770 ${user} ${group} - -";

        # Before upstream's setup, so its pinned `settings` still land on top
        # of these defaults (as in the user service's activation).
        system.activationScripts.hermes-managed-defaults =
          lib.mkIf (hmUser.programs.hermes.defaultConfigFile or null != null)
            {
              deps = [ "users" ];
              text = ''
                install -d -o ${user} -g ${group} -m 2770 ${cfg.stateDir} ${hermesHome}
                ${runAsHermes} ${lib.getExe pkgs.managed-config-merge} \
                  --defaults ${hmUser.programs.hermes.defaultConfigFile} ${hermesHome}/config.yaml \
                  || echo "hermes-system: could not merge config.yaml defaults" >&2
              '';
            };
        system.activationScripts.hermes-agent-setup.deps = lib.mkIf (
          hmUser.programs.hermes.defaultConfigFile or null != null
        ) [ "hermes-managed-defaults" ];

        system.activationScripts.hermes-system-after-setup = {
          deps = [ "hermes-agent-setup" ];
          text = ''
            # Upstream installs each file with `install -D`, which creates any
            # missing parent directory (e.g. a new profiles/<name>) as root, so
            # the gateway can't write its lock files there and crash-loops.
            find ${hermesHome} -xdev -type d -user root -exec chown ${user}:${group} {} +
            # Upstream writes .managed = true for the CLI; managed mode off.
            install -o ${user} -g ${group} -m 0644 ${pkgs.writeText "hermes-unmanaged" "false"} ${hermesHome}/.managed
          ''
          # profileEnvTemplates: each profile's own .env
          + lib.concatMapStrings (
            profile:
            lib.optionalString (templates ? "profile-${profile}") ''
              install -d -o ${user} -g ${group} ${hermesHome}/profiles/${profile}
              ln -sfn ${systemTemplatePath "profile-${profile}"} ${hermesHome}/profiles/${profile}/.env
              chown -h ${user}:${group} ${hermesHome}/profiles/${profile}/.env
            ''
          ) (builtins.attrNames cfg.profileEnvTemplates)
          + lib.optionalString (team != null) (
            lib.concatMapStrings (name: ''
              ${lib.optionalString (templates ? team) ''
                if [ -d ${hermesHome}/profiles/${name} ]; then
                  ln -sfn ${systemTemplatePath "team"} ${hermesHome}/profiles/${name}/.env
                  chown -h ${user}:${group} ${hermesHome}/profiles/${name}/.env
                fi
              ''}
              # Bundled skills for Nix-written profiles (see hermes-build-team.nix).
              ${runAsHermes} env HOME=${cfg.stateDir} HERMES_HOME=${hermesHome} ${hermesBin} \
                -p ${name} skills opt-in --sync >/dev/null 2>&1 \
                || echo "hermes-system: could not seed bundled skills into profile ${name}" >&2
            '') (team.setupProfiles or team.roleNames)
          );
        };

        # The profiles' SSH terminal backend and the supervisor log in to
        # agent-worker with this key. Loopback only, so a new host key is
        # accepted rather than asked about (the service has nobody to ask).
        programs.ssh.extraConfig =
          lib.optionalString hasWorker ''
            Match host 127.0.0.1,::1 user ${worker.user} localuser ${user}
              IdentityFile ${cfg.agentWorkerKey}
              IdentitiesOnly yes
              IdentityAgent none
              ForwardAgent no
              StrictHostKeyChecking accept-new
          ''
          # The deploy-key aliases the service user's git config rewrites to
          # (github.deployKeys). HostKeyAlias: checked against github.com's
          # known host key.
          + lib.concatStrings (
            lib.mapAttrsToList (repo: secret: ''
              Match host ${deployKeyHost repo} localuser ${user}
                HostName github.com
                HostKeyAlias github.com
                User git
                IdentityFile ${config.sops.secrets.${secret}.path}
                IdentitiesOnly yes
                IdentityAgent none
            '') cfg.github.deployKeys
          );

        # Weekly retrospective card (replaces the user timer).
        systemd.services.hermes-build-team-retro = lib.mkIf (team != null && team.retroSchedule != null) {
          description = "Create the weekly retrospective card for the Hermes build team";
          environment = {
            HOME = cfg.stateDir;
            HERMES_HOME = hermesHome;
          };
          serviceConfig = {
            Type = "oneshot";
            User = user;
            Group = group;
            # The user timer's script: the card's body lists the cards to review.
            ExecStart = lib.getExe team.retroCard;
            UMask = "0007";
          };
        };
        systemd.timers.hermes-build-team-retro = lib.mkIf (team != null && team.retroSchedule != null) {
          description = "Weekly retrospective card for the Hermes build team";
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnCalendar = team.retroSchedule;
            Persistent = true;
          };
        };

        # Board watch and kanban.db backup (replace the user timers of
        # hermes-board-watch.nix): same scripts, run as the service user
        # against the system gateway and board, with state and backups under
        # stateDir (persisted with it).
        # Weekly pebble-scout (replace the user timer of the hermes module):
        # one start card at most per run, as the service user.
        systemd.services.hermes-pebble-scout = {
          description = "Weekly pebble-scout: create at most one start card";
          environment = {
            HOME = cfg.stateDir;
            HERMES_HOME = hermesHome;
          };
          serviceConfig = {
            Type = "oneshot";
            User = user;
            Group = group;
            ExecStart = lib.getExe pebbleScoutPlan;
            UMask = "0007";
          };
        };
        systemd.timers.hermes-pebble-scout = {
          description = "Weekly pebble-scout timer";
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnCalendar = pebbleScoutSchedule;
            Persistent = true;
          };
        };
        systemd.services.hermes-board-watch = lib.mkIf (boardWatch != null) {
          description = "Hermes board watch: gateway liveness + board checks, alerting new findings once";
          environment = {
            HOME = cfg.stateDir;
            HERMES_HOME = hermesHome;
            KANBAN_DB = "${hermesHome}/kanban.db";
            XDG_STATE_HOME = "${cfg.stateDir}/.local/state";
            HERMES_GATEWAY_SCOPE = "--system";
          };
          serviceConfig = {
            Type = "oneshot";
            User = user;
            Group = group;
            EnvironmentFile = lib.optional (templates ? boardWatch) (systemTemplatePath "boardWatch");
            ExecStart = lib.getExe boardWatch.scripts.watch;
            UMask = "0007";
          };
        };
        systemd.timers.hermes-board-watch = lib.mkIf (boardWatch != null) {
          description = "Run the Hermes board watch";
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnActiveSec = "2min";
            OnUnitActiveSec = boardWatch.interval;
          };
        };
        # Start released cards while fewer than autoDispatch.maxRunning are
        # running (default 2; the gateway's own dispatcher stays off: on
        # 2026-12-06 it fanned out and ran up to 8 at once). One at a time held
        # every card behind the slowest (G5 kept the board ~3 h on 2026-12-08).
        # Only cards someone released (ready) are started; created-blocked
        # cards wait for the main profile or Tom to unblock them.
        systemd.services.hermes-board-advance = lib.mkIf cfg.autoDispatch.enable {
          description = "Hermes board advance: reclaim cards orphaned by a restart, start ready cards while fewer than maxRunning are running";
          environment = {
            HOME = cfg.stateDir;
            HERMES_HOME = hermesHome;
          }
          // scratchEnv;
          path = [
            pkgs.jq
            svc.package
          ];
          # A restart of hermes-agent (any deploy that changes Hermes, such as
          # merging one of the board's own PRs) kills the running card's
          # worker: the run gets a `worker_lost` event but the card stays
          # "running" with no process, which would hold the board forever.
          # Reclaim those first; the card goes back to ready and is started
          # again below.
          script = ''
            for id in $(hermes kanban list --json | jq -r '.[] | select(.status == "running") | .id'); do
              card=$(hermes kanban show "$id" --json) || continue
              if jq -e '(.runs[-1] // {}) as $run
                  | $run.status == "running"
                    and any(.events[]; .kind == "worker_lost" and .run_id == $run.id)' \
                  <<<"$card" >/dev/null; then
                run=$(jq -r '.runs[-1].id' <<<"$card")
                hermes kanban comment --author operator "$id" \
                  "board-advance: run $run lost its worker (Hermes restarted, e.g. a deploy); reclaimed so it starts again." || true
                hermes kanban reclaim "$id"
                echo "reclaimed $id (run $run: worker_lost)"
              fi
            done

            # Blocked cards a person has answered go back to ready, so the
            # dispatch below can start them. Its failure must not stop dispatch.
            ${lib.getExe boardResume} ${lib.escapeShellArgs cfg.autoDispatch.resumeOnCommentFrom} \
              || echo "board-advance: resuming answered cards failed" >&2

            # Ready cards held over a pull request they didn't open: released
            # here, started by the dispatch below.
            ${lib.getExe boardRelease} \
              || echo "board-advance: releasing held cards failed" >&2

            # Every time, even with the board full or nothing ready: dispatch is
            # also what notices a "running" card whose worker died (crashed,
            # timed out) and reclaims it. Skipping it while two such cards
            # counted as running held the board all night (2026-12-08, after
            # barliman ran out of memory). --max is the dispatcher's cap on
            # running cards (the ones already running included), not a count
            # of new ones, so it never starts more than that.
            # Not while the board is paused (hermes-board-pause): the steps above
            # only put cards back to ready, and a dead "running" card waits for
            # the pause to end.
            if pause=$(${lib.getExe boardPause} --active); then
              echo "board-advance: $pause; not dispatching"
              exit 0
            fi
            hermes kanban dispatch --max ${toString cfg.autoDispatch.maxRunning}
          '';
          serviceConfig = {
            Type = "oneshot";
            User = user;
            Group = group;
            # The same umask as hermes-agent: `dispatch` creates the card's
            # worktree, which agent-worker (group projects.group) has to write.
            # Under the default 0022 its folders came out 0755 and the worker
            # was locked out. The other units here match it for the same reason.
            UMask = "0007";
          };
        };
        systemd.timers.hermes-board-advance = lib.mkIf cfg.autoDispatch.enable {
          description = "Run the Hermes board advance";
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnActiveSec = "4min";
            OnUnitActiveSec = cfg.autoDispatch.interval;
          };
        };

        # Review comments on the agents' pull requests back to the board
        # (hermes-git-publish.nix's prWatch), with git_publish's state.
        systemd.services.hermes-pr-watch = lib.mkIf prWatch.enable {
          description = "Hermes PR watch: review comments to follow-up cards, retro on merge";
          environment = {
            HOME = cfg.stateDir;
            HERMES_HOME = hermesHome;
            XDG_STATE_HOME = "${cfg.stateDir}/.local/state";
          };
          serviceConfig = {
            Type = "oneshot";
            User = user;
            Group = group;
            ExecStart = lib.getExe prWatch.package;
            UMask = "0007";
          };
        };
        systemd.timers.hermes-pr-watch = lib.mkIf prWatch.enable {
          description = "Run the Hermes PR watch";
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnActiveSec = "3min";
            OnUnitActiveSec = prWatch.interval;
          };
        };

        systemd.services.hermes-board-backup = lib.mkIf (boardWatch != null) {
          description = "Daily read-only backup of the Kanban board database";
          environment = {
            HERMES_HOME = hermesHome;
            HERMES_BOARD_BACKUP_DIR = "${cfg.stateDir}/board-backups";
          };
          serviceConfig = {
            Type = "oneshot";
            User = user;
            Group = group;
            ExecStart = lib.getExe boardWatch.scripts.backup;
            UMask = "0007";
          };
        };
        systemd.timers.hermes-board-backup = lib.mkIf (boardWatch != null) {
          description = "Run the daily Kanban board database backup";
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnCalendar = "daily";
            Persistent = true;
          };
        };

        # Fixed-path real planner: the wrapper above forwards --dry-run here
        # via sudo, so sudoers can match a stable path. Root-only: nobody but
        # sudo's granted invocation reaches it.
        environment.etc."pebble-scout-plan-real" = {
          text = ''
            #!/usr/bin/env bash
            HOME=${cfg.stateDir}
            HERMES_HOME=${hermesHome}
            exec ${lib.getExe pebbleScoutPlan} --dry-run "$@"
          '';
          mode = "0750";
          user = "root";
          group = "${group}";
        };
        # Lab (agent-worker) runs only this dry-run, as the service user.
        security.sudo.extraRules = lib.optional hasWorker {
          users = [ worker.user ];
          # The fixed script always forces --dry-run; only the wrapper's
          # arg check and sudoers gate this path.
          commands = [
            {
              command = "/etc/pebble-scout-plan-real";
              options = [ "NOPASSWD" ];
            }
            {
              command = "/etc/pebble-scout-plan-real *";
              options = [ "NOPASSWD" ];
            }
          ];
          runAs = user;
        };
        environment.systemPackages = [
          migrate
          cli
          boardPause
          cardsRunning
          # Read-only journal evidence tool (bill/smeagol only), on the
          # service's system PATH for the board/triage workers.
          pkgs.journal-evidence
          # The lab's dry-run entry point (see the pebble-scout notes above).
          pebbleScoutPlanLab
        ]
        ++ lib.optional (cfg.github.appId != null) githubToken;
      }

      # ── Deploy hold: no deploy in the middle of a running card ───────────
      # Twice on 2026-12-20 a deploy restarted Hermes mid-card and the cards
      # started over. comin now waits for confirmation (at most maxMinutes),
      # and this timer gives it as soon as the board has no running card. If
      # the timer can't read the board, comin's own deadline still deploys.
      (lib.mkIf cfg.deployHold.enable {
        services.comin.deployConfirmer = {
          mode = "auto";
          autoconfirm_duration = cfg.deployHold.maxMinutes * 60;
        };
        systemd.services.hermes-deploy-hold = {
          description = "Confirm a waiting comin deploy once it can't interrupt a Hermes card";
          path = [
            pkgs.coreutils
            pkgs.jq
            config.services.comin.package
            cardsRunning
          ];
          environment.HOLD_UNITS = lib.concatStringsSep " " cfg.deployHold.units;
          script = "exec ${pkgs.bash}/bin/bash ${./hermes-deploy-hold.sh}";
          serviceConfig.Type = "oneshot";
        };
        systemd.timers.hermes-deploy-hold = {
          description = "Check every minute whether a waiting deploy can go ahead";
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnActiveSec = "1min";
            OnUnitActiveSec = "1min";
          };
        };
      })

      # ── Projects: clones the service and agent-worker share ──────────────
      (lib.mkIf (cfg.projects.repos != { }) {
        users.groups.${cfg.projects.group}.members = [
          user
          cfg.fromUser
        ]
        ++ lib.optional hasWorker worker.user;

        systemd.tmpfiles.rules = [
          "d ${cfg.projects.root} 2770 ${user} ${cfg.projects.group} - -"
          # scratchEnv's root: setgid, so each card's dir is group-writable
          # by agent-worker.
          "d ${scratchEnv.HERMES_KANBAN_WORKSPACES_ROOT} 2770 ${user} ${cfg.projects.group} - -"
        ];

        # Upstream's units run with ProtectSystem=strict (only stateDir is
        # writable), but the dispatcher, in the gateway or started from a chat
        # in the dashboard, creates each project card's worktree under
        # <clone>/.worktrees/<card id>.
        systemd.services.hermes-agent.serviceConfig.ReadWritePaths = [ cfg.projects.root ];
        systemd.services.hermes-backend.serviceConfig.ReadWritePaths =
          lib.mkIf (svc.backend.mode != "none")
            [
              cfg.projects.root
            ];

        # Git refuses a repository owned by another user; the clones belong to
        # the service user and agent-worker works in them too.
        programs.git = {
          enable = true;
          config.safe.directory = [ "${cfg.projects.root}/*" ];
        };

        systemd.services.hermes-projects-sync = {
          description = "Clone or fetch Hermes's project repos and register them as Hermes projects";
          wantedBy = [ "multi-user.target" ];
          wants = [ "network-online.target" ];
          after = [
            "network-online.target"
            "hermes-agent.service"
          ];
          environment.HOME = cfg.stateDir;
          serviceConfig = {
            Type = "oneshot";
            User = user;
            Group = cfg.projects.group;
            UMask = "0007";
            ExecStart = lib.getExe projectsSync;
          };
        };
        # Keeps the clones' origin/* current: the build team's shells have no
        # network, so cards branch from whatever the last fetch brought.
        systemd.timers.hermes-projects-sync = {
          description = "Fetch Hermes's project repos";
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnActiveSec = "5min";
            OnUnitActiveSec = "15min";
          };
        };

        # See worktreeInputs above. Often, so a new card's worktree has its
        # inputs before the card's first `make check-*`.
        systemd.services.hermes-worktree-inputs = {
          description = "Fetch the flake inputs Hermes's clones and card worktrees pin, for the offline build team";
          wants = [ "network-online.target" ];
          after = [ "network-online.target" ];
          environment.HOME = cfg.stateDir;
          serviceConfig = {
            Type = "oneshot";
            User = user;
            Group = cfg.projects.group;
            UMask = "0007";
            ExecStart = lib.getExe worktreeInputs;
          };
        };
        systemd.timers.hermes-worktree-inputs = {
          description = "Fetch the flake inputs Hermes's card worktrees pin";
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnActiveSec = "2min";
            OnUnitActiveSec = "3min";
          };
        };
      })
    ]
  );
}
