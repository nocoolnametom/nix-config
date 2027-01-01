###############################################################################
#
#  agent-worker - a low-privilege Unix user for an AI coding agent's shell
#
#  The agent itself (a Hermes profile) runs as the normal user, because Hermes
#  Kanban spawns workers under the dispatcher's own uid. What gets confined is
#  where its tools run: the profile uses Hermes's SSH terminal backend pointed
#  at this user on loopback. Hermes runs terminal calls and its file tools
#  (read, write, patch, search are shell commands through the backend's
#  execute()) over that connection, so they happen as this user. So does
#  execute_code (Python on this side, file RPC back to Hermes). Tools that run
#  inside Hermes itself (web, browser, cron, memory) are outside this
#  confinement; the worker profile turns them off.
#
#  What this user can NOT do, by construction rather than by instruction:
#   - read the normal user's home (~/.ssh, ~/.hermes, repos): those are 0700
#   - read group-shared data: it is in no extra groups (not wheel = no sudo,
#     not users, not docker = not root via the socket). The one exception,
#     with vmTests.enable, is kvm: it may run VMs, which doesn't make it root.
#     Another module may add it to a group of its own that shares one folder
#     (model-trials: to write trial requests and read their results)
#   - decrypt secrets: it holds no sops/age key
#   - push to GitHub: it is given no credentials there (it clones the public
#     repo over https)
#   - log in from anywhere but this machine: sshd only accepts it from
#     loopback, and its authorized keys carry from="127.0.0.1,::1"
#   - reach the network, or any service on this machine: the firewall rejects
#     every connection it opens, loopback included, and lets through only its
#     replies on connections made to it (the SSH session the agent drives it
#     over). Loopback matters too: Caddy's admin API and Ollama listen there
#     without a login, so a worker allowed on lo could rewrite the web server
#     config or load and delete models. A rule in its instructions wasn't
#     enough: in an evaluation run it probed a real third-party mail server
#     to reproduce a bug. Nix still works: builds and substitution run in the nix daemon
#     (as nixbld users), and locked flake inputs are already in the store.
#     What breaks is anything that downloads as this user: `git fetch`,
#     `nix build nixpkgs#...` (registry lookup) and new, uncached inputs.
#
#  What it CAN do: build with Nix (allowed-users, not trusted-users), edit
#  and `git add` in its own clone, and open SSH (port 22 only) to the hosts in
#  `targets`, with a key it alone holds (`targetKeySecret`). There it logs in
#  as the account hosts/common/optional/services/agent-target.nix creates: no
#  sudo, no root-equivalent groups, only the access each target grants. The
#  list of targets, and what each grants, is the real blast radius.
#
###############################################################################

{
  config,
  configVars,
  inputs,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.agent-worker;

  # Every input of this flake, and their inputs in turn, once each. self is
  # left out: it is this repo, and its `inputs` would lead straight back here.
  flakeInputSources = map (item: item.key) (
    builtins.genericClosure {
      startSet = map (input: {
        key = input.outPath;
        inherit input;
      }) (builtins.attrValues (builtins.removeAttrs inputs [ "self" ]));
      operator =
        item:
        map (input: {
          key = input.outPath;
          inherit input;
        }) (builtins.attrValues (item.input.inputs or { }));
    }
  );

  targetAddress =
    name:
    configVars.networking.subnets.${name}.ip
      or (throw "services.agent-worker.targets: no configVars.networking.subnets.${name}.ip");
  # The worker's own SSH client config: a short name per target. Root-owned
  # in the store, which OpenSSH accepts for a user's config.
  targetSshConfig = pkgs.writeText "agent-worker-ssh-config" (
    lib.concatMapStrings (name: ''
      Host ${name}
        HostName ${targetAddress name}
        User ${cfg.targetUser}
        IdentityFile ${cfg.home}/.ssh/id_ed25519
        IdentitiesOnly yes
        StrictHostKeyChecking accept-new

    '') cfg.targets
  );

  # Login from this machine only, and nothing tunnelled through it.
  keyOptions = ''from="127.0.0.1,::1",no-agent-forwarding,no-port-forwarding,no-X11-forwarding'';

  # Lists or stops the worker's processes by the task tag (taskEnvVar) they
  # inherited from the SSH session that started them. Run as the worker, so
  # it can only see and signal the worker's own processes.
  reapScript = pkgs.writeShellApplication {
    name = "agent-worker-reap";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.gnugrep
      pkgs.gnused
    ];
    text = ''
      var=${lib.escapeShellArg cfg.taskEnvVar}

      usage() {
        echo "usage: agent-worker-reap --list | <task-id>..." >&2
        echo "  --list      print '<task-id> <pid>' for every tagged process" >&2
        echo "  <task-id>   SIGTERM that task's processes, SIGKILL what is left after 10 s" >&2
        exit 2
      }

      # "<task> <pid>" for each process carrying the tag. Only this user's
      # processes have a readable environ; grep -s skips the rest.
      tagged() {
        grep -azsH -m1 "^$var=" /proc/[0-9]*/environ \
          | tr '\0' '\n' \
          | sed -n "s|^/proc/\([0-9]*\)/environ:$var=\(.*\)$|\2 \1|p" \
          || true
      }

      pids_of() {
        tagged | while read -r task pid; do
          [ "$task" = "$1" ] && printf '%s\n' "$pid"
        done
        return 0
      }

      [ $# -ge 1 ] || usage
      if [ "$1" = "--list" ]; then
        tagged
        exit 0
      fi

      for task in "$@"; do
        [[ "$task" =~ ^[A-Za-z0-9_.-]+$ ]] || { echo "invalid task id: $task" >&2; exit 2; }
        mapfile -t pids < <(pids_of "$task")
        [ ''${#pids[@]} -gt 0 ] || continue
        kill -TERM "''${pids[@]}" 2>/dev/null || true
        for _ in $(seq 20); do
          mapfile -t left < <(pids_of "$task")
          [ ''${#left[@]} -eq 0 ] && break
          sleep 0.5
        done
        mapfile -t left < <(pids_of "$task")
        [ ''${#left[@]} -gt 0 ] && kill -KILL "''${left[@]}" 2>/dev/null || true
        echo "reaped $task: ''${#pids[@]} process(es)"
      done
    '';
  };
in
{
  options.services.agent-worker = {
    enable = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Create the low-privilege user that AI coding agents run their shells as.";
    };

    user = lib.mkOption {
      type = lib.types.str;
      default = "agent-worker";
      description = "Name of the user, and of its own group.";
    };

    home = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/agent-worker";
      description = ''
        Home directory: holds the repo clones and the worker's own SSH keys.
        Persist it on impermanence hosts.
      '';
    };

    vmTests.enable = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = ''
        Let the worker user run KVM virtual machines (adds it to the kvm
        group). The eval harness boots each changed host's config as a
        throwaway VM (`config.system.build.vm`) to check it. It does that as
        this user, not as the main user, because the VM's runner script is
        built from the worker's own config: whatever that config puts in it
        then runs with the worker's limits (no network, no secrets, no other
        homes).
      '';
    };

    taskEnvVar = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = "HERMES_KANBAN_TASK";
      description = ''
        Environment variable that sshd accepts from the dispatcher (the
        agent's SSH backend forwards it with SendEnv) to tag every process a
        task starts with that task's id. `agent-worker-reap` uses the tag to
        stop what a task left running once its agent is gone: an agent killed
        at its time limit takes only its own process with it, and commands it
        started over SSH would otherwise run on. null accepts no variable.
      '';
    };

    sessionVariables = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      example = {
        NIX_SECRETS_PATH = "/var/lib/projects/nix-secrets";
      };
      description = ''
        Environment variables sshd sets in every session of the worker (its
        `SetEnv`), which is every shell the agent runs. For settings the
        worker's own commands read, e.g. NIX_SECRETS_PATH for the flake's
        checks (Makefile). Values may not contain whitespace or quotes.
      '';
    };

    dispatcherKeys = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = ''
        SSH public keys allowed to log in as the worker (from loopback only):
        the key the agent's SSH terminal backend uses. With none, nobody can
        log in as the worker.
      '';
    };

    targets = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [
        "durin"
        "feanor"
      ];
      description = ''
        Hosts (names under configVars.networking.subnets) the worker may SSH
        to, on port 22 and nothing else. Each must import agent-target.nix,
        which creates the account the key logs in to. `ssh <name>` works from
        the worker's shell.
      '';
    };

    targetKeySecret = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "homelab/agent-worker/ssh-key";
      description = ''
        sops secret holding the private key (OpenSSH ed25519, no passphrase)
        for the targets, installed as the worker's ~/.ssh/id_ed25519 and
        readable by it alone. Its public half is agent-target.nix's
        publicKeyFile.
      '';
    };

    targetUser = lib.mkOption {
      type = lib.types.str;
      default = "hermes-agent";
      description = "Account name on the targets (agent-target.nix's `user`).";
    };

    git = {
      name = lib.mkOption {
        type = lib.types.str;
        default = "agent-worker";
        description = "Commit author name for the worker's commits (it has no other git identity).";
      };
      email = lib.mkOption {
        type = lib.types.str;
        default = "${cfg.user}@localhost";
        defaultText = lib.literalExpression ''"''${user}@localhost"'';
        description = "Commit author email for the worker's commits.";
      };
    };

    packages = lib.mkOption {
      type = lib.types.listOf lib.types.package;
      default = with pkgs; [
        git
        opencode
        ripgrep
        jq
        yt-dlp
        nixfmt
        # Hermes's execute_code runs Python on the remote side of its SSH
        # backend, and refuses ("Python 3 is not available in the ssh terminal
        # environment") when the worker has none.
        python3
        # Read-only journal evidence tool (bill/smeagol only). The card
        # worker calls it instead of raw SSH/journalctl; it never returns or
        # executes a shell. The hermes/board side also gets it via
        # hermes-system's systemPackages (it is on the `hermes` service's PATH).
        journal-evidence
      ];
      defaultText = lib.literalExpression "with pkgs; [ git opencode ripgrep jq yt-dlp nixfmt python3 journal-evidence ]";
      description = "Tools on the worker's PATH. nix and nixos-rebuild come from the system.";
    };

    memory = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = {
        MemoryHigh = "40%";
        MemoryMax = "50%";
        MemorySwapMax = "8G";
      };
      description = ''
        systemd memory limits for everything the worker runs (its user slice),
        as percentages of RAM or sizes. Over MemoryMax the kernel kills inside
        the slice only. Without this, one `nix flake check` (every host in one
        evaluator, 60 GB) filled RAM and swap on barliman (2026-12-08) and
        took the Hermes gateway and every running card down with it. Nix
        builds run in the daemon, outside the slice.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    users.groups.${cfg.user} = { };
    users.users.${cfg.user} = {
      # Normal user: SSH login needs a real shell. Deliberately no other
      # extraGroups - see the header.
      isNormalUser = true;
      extraGroups = lib.optional cfg.vmTests.enable "kvm";
      group = cfg.user;
      home = cfg.home;
      createHome = true;
      homeMode = "770";
      packages = cfg.packages ++ lib.optional (cfg.taskEnvVar != null) reapScript;
      openssh.authorizedKeys.keys = map (key: "${keyOptions} ${key}") cfg.dispatcherKeys;
      # The worker only takes SSH sessions and runs no user services, so it has
      # no use for a user manager that outlives them. Declared because barliman
      # picked up an imperative `enable-linger` (2026-11-27): when the OOM killer
      # took out user@<uid>.service, lingering kept /run/user/<uid> and its dead
      # D-Bus socket around, and every `nixos-rebuild switch` after that failed
      # (exit 4) reloading this user's units. `false` makes activation run
      # `loginctl disable-linger`, so logind stops and cleans up the manager
      # once the last session ends.
      linger = false;
    };

    # The limits go on user-<uid>.slice, and the uid is allocated, not
    # declared, so they're applied at boot (and on every switch that changes
    # them) once the uid is known. --runtime: nothing left in /etc.
    systemd.services.agent-worker-memory = lib.mkIf (cfg.memory != { }) {
      description = "Memory limits for agent-worker's sessions";
      wantedBy = [ "multi-user.target" ];
      after = [ "systemd-logind.service" ];
      path = [
        pkgs.coreutils
        pkgs.systemd
      ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
      };
      script = ''
        systemctl set-property --runtime "user-$(id -u ${cfg.user}).slice" ${
          lib.escapeShellArgs (lib.mapAttrsToList (k: v: "${k}=${v}") cfg.memory)
        }
      '';
    };

    # Without an identity `git commit` refuses, and committing is how the
    # worker hands work on (its commits leave the box only as a git bundle the
    # host pulls; it has no network). A link, so an edit inside the box
    # doesn't survive the next switch.
    systemd.tmpfiles.settings."10-agent-worker-git" = {
      # The shell's starting directory for Hermes profiles on the ssh backend
      # (their terminal.cwd). Hermes's ssh backend always starts there, never
      # in a card's workspace, so it is empty on purpose: a relative path
      # fails instead of landing in some clone that happens to sit beside it
      # (2026-12-19: cards started in this home edited a stale clone in it).
      "${cfg.home}/no-card-workspace".d = {
        user = cfg.user;
        group = cfg.user;
        mode = "0755";
      };
      "${cfg.home}/no-card-workspace/README"."L+".argument = toString (
        pkgs.writeText "agent-worker-no-card-workspace-README" ''
          This directory is empty on purpose. It is not your workspace.

          Your card's workspace is the path on the card's `workspace:` line
          (for example /var/lib/hermes-projects/nix-config/.worktrees/t_<card>).
          Use absolute paths under it for every read, edit and command,
          e.g. `git -C <workspace> status` and patch paths starting with
          <workspace>/. Relative paths resolve here and will not find the repo.
        ''
      );
      "${cfg.home}/.config".d = {
        user = cfg.user;
        group = cfg.user;
        mode = "0700";
      };
      "${cfg.home}/.config/git".d = {
        user = cfg.user;
        group = cfg.user;
        mode = "0700";
      };
      "${cfg.home}/.config/git/config"."L+".argument = toString (
        (pkgs.formats.gitIni { }).generate "agent-worker-gitconfig" {
          user = {
            inherit (cfg.git) name email;
          };
          init.defaultBranch = "main";
          # The worker's job is working in repositories other users own (e.g.
          # hermes-system's clones and card worktrees, owned by the hermes
          # user), and git refuses a repository with another owner. The
          # system-wide prefix entries (`/var/lib/hermes-projects/*`) satisfy
          # the git CLI, but Nix opens flakes through libgit2, which accepts
          # only an exact path or "*": without this, `nix eval`/`make check-*`
          # in a card's worktree fails with "is not owned by current user",
          # and cards burned hours working around it (G5, 2026-12-08). The
          # worktrees are made per card, so exact paths can't be listed. Safe
          # enough here: the check guards against another user's repo config
          # running code, and this user only reaches repos it is let into.
          safe.directory = "*";
        }
      );
    };

    # openssh.nix sets AllowGroups with lib.mkDefault [ "wheel" ]. A plain
    # definition here would REPLACE that list and lock every wheel user out;
    # defining it at the same mkDefault priority makes the two lists merge.
    # AllowUsers has no such default, so a plain list merges normally.
    services.openssh.settings.AllowGroups = lib.mkDefault [ cfg.user ];
    services.openssh.settings.AllowUsers = [
      "${cfg.user}@127.0.0.1"
      "${cfg.user}@::1"
    ];
    # A Match block runs to the end of the file, so keep it last.
    services.openssh.extraConfig = lib.mkIf (cfg.taskEnvVar != null || cfg.sessionVariables != { }) (
      lib.mkAfter (
        "Match User ${cfg.user}\n"
        + lib.optionalString (cfg.taskEnvVar != null) "  AcceptEnv ${cfg.taskEnvVar}\n"
        + lib.optionalString (cfg.sessionVariables != { }) (
          "  SetEnv "
          + lib.concatStringsSep " " (lib.mapAttrsToList (n: v: "${n}=${v}") cfg.sessionVariables)
          + "\n"
        )
      )
    );

    # The worker evaluates this flake but can't download (see the header), so
    # every input has to be in the store already. The nightly GC deleted the
    # ones the system doesn't reference (2026-10-14: 211,341 paths), and after
    # that bombadil no longer evaluated for the worker ("unable to download
    # ...haskell-flake..."). Keeping them all in the system closure makes them
    # GC roots. A task whose flake.lock adds a new input still needs it
    # fetched once by someone with network access. Private inputs (nix-secrets)
    # are in this list too: fine while the host serves and pushes no binary
    # cache, which barliman doesn't.
    system.extraDependencies = flakeInputSources;

    # Use the Nix daemon (builds, evaluation) without being trusted: a
    # trusted user can change substituters and settings, which is root.
    nix.settings.allowed-users = [ cfg.user ];

    # Replies only (see the header). sshd's per-session process runs as the
    # worker, so the SSH session's own packets carry its uid; they belong to
    # a connection someone else opened, hence ESTABLISHED. Its own chain, so
    # a firewall reload replaces the rules instead of stacking copies. ip46tables is defined
    # by the NixOS firewall script and applies each rule to IPv4 and IPv6.
    assertions = [
      {
        assertion = lib.all (v: builtins.match ".*[[:space:]\"'].*" v == null) (
          lib.attrValues cfg.sessionVariables
        );
        message = "services.agent-worker.sessionVariables: values may not contain whitespace or quotes (they go into sshd's SetEnv line).";
      }
      {
        assertion = config.networking.firewall.enable && !config.networking.nftables.enable;
        message = "services.agent-worker blocks the worker's network with iptables rules; it needs networking.firewall with the iptables backend.";
      }
      {
        assertion = cfg.targets == [ ] || cfg.targetKeySecret != null;
        message = "services.agent-worker.targets needs targetKeySecret (the key the worker logs in to them with).";
      }
    ];

    sops.secrets = lib.mkIf (cfg.targetKeySecret != null) {
      ${cfg.targetKeySecret} = {
        owner = cfg.user;
        group = cfg.user;
        mode = "0400";
        path = "${cfg.home}/.ssh/id_ed25519";
      };
    };
    # `d` also fixes owner and mode if sops created the directory first.
    systemd.tmpfiles.rules = lib.optionals (cfg.targets != [ ]) [
      "d ${cfg.home}/.ssh 0700 ${cfg.user} ${cfg.user} -"
      "L+ ${cfg.home}/.ssh/config - - - - ${targetSshConfig}"
    ];
    networking.firewall.extraCommands = ''
      ip46tables -N agent-worker-out 2>/dev/null || ip46tables -F agent-worker-out
      ip46tables -A agent-worker-out -o lo -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
      ${
        lib.concatMapStrings (name: ''
          iptables -A agent-worker-out -p tcp -d ${targetAddress name} --dport 22 -j RETURN
        '') cfg.targets
      }      ip46tables -A agent-worker-out -j REJECT
      ip46tables -D OUTPUT -m owner --uid-owner ${cfg.user} -j agent-worker-out 2>/dev/null || true
      ip46tables -I OUTPUT -m owner --uid-owner ${cfg.user} -j agent-worker-out
    '';
    networking.firewall.extraStopCommands = ''
      ip46tables -D OUTPUT -m owner --uid-owner ${cfg.user} -j agent-worker-out 2>/dev/null || true
      ip46tables -F agent-worker-out 2>/dev/null || true
      ip46tables -X agent-worker-out 2>/dev/null || true
    '';
  };
}
