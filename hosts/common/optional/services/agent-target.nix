###############################################################################
#
#  agent-target - an SSH account on this host for the homelab's AI agents
#
#  The agents' shells run sandboxed as agent-worker on the agent host (see
#  hosts/common/optional/services/agent-worker.nix). That user holds one SSH
#  key, and may open SSH connections to the hosts listed in its `targets`
#  and nowhere else. Importing this module makes a host one of those
#  targets: it adds the account the key logs in to.
#
#  What the account gets, by construction:
#   - login only with the agent key, only from the agent host's address, and
#     with no forwarding of ports, agents or X11, so it can't be used as a
#     hop to anywhere else;
#   - no sudo, and no group that is root by another name (wheel, docker,
#     podman, libvirtd, disk, ...): an assertion refuses those;
#   - the host's limited-access data only when `allowLimitedAccess` says so;
#   - its own home, and the `writablePaths` the host lists, owned by it;
#   - use of the Nix daemon as an untrusted user, for `nix shell` tools;
#   - only where `persistentJobs` is on: jobs that outlive the SSH session
#     (`systemd-run --user`), for work longer than an agent's card, such as
#     model training, optionally held under a memory cap;
#   - only where `lemonadeHost` is set: the regular key to that host's
#     Lemonade, in an env file only the account reads.
#  Everything else is what any unprivileged local user can read.
#
#  What it is for: reading state, moving data, running jobs. Not for
#  changing the host: whatever can run nixos-rebuild here is root here, so
#  configuration changes go through nix-config (an agent prepares a branch,
#  a human merges it, comin deploys).
#
###############################################################################
{
  config,
  lib,
  configLib,
  configVars,
  ...
}:
let
  cfg = config.services.agent-target;

  # Groups that hand out root, or everything a root could read, under
  # another name.
  rootEquivalentGroups = [
    "wheel"
    "root"
    "docker"
    "podman"
    "libvirtd"
    "lxd"
    "incus-admin"
    "disk"
    "kvm"
    "adm"
    "shadow"
    "sudo"
    "nixbld"
    "keys"
  ];
  # The owner's limited-access tier (see AGENTS.md).
  limitedAccessGroups = [ "datadat" ];

  # `restrict` turns off every forwarding and the pty; Hermes's SSH backend
  # runs commands without one.
  agentKey = lib.removeSuffix "\n" (builtins.readFile cfg.publicKeyFile);
  keyOptions = ''from="${lib.concatStringsSep "," cfg.allowFrom}",restrict'';
in
{
  options.services.agent-target = {
    enable = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Add the account the homelab's agents log in to over SSH.";
    };

    user = lib.mkOption {
      type = lib.types.str;
      default = "hermes-agent";
      description = "Name of the account, and of its own group.";
    };

    home = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/${cfg.user}";
      defaultText = lib.literalExpression ''"/var/lib/''${services.agent-target.user}"'';
      description = ''
        Home directory. It can be ephemeral on impermanence hosts: the
        account keeps nothing there that has to survive a reboot.
      '';
    };

    publicKeyFile = lib.mkOption {
      type = lib.types.path;
      default = configLib.relativeToRoot "hosts/common/users/${configVars.username}/agent-worker-keys/homelab-targets.pub";
      defaultText = lib.literalExpression "hosts/common/users/<username>/agent-worker-keys/homelab-targets.pub";
      description = "Public half of the agent-worker's SSH key.";
    };

    allowFrom = lib.mkOption {
      type = lib.types.nonEmptyListOf lib.types.str;
      default = [ configVars.networking.subnets.barliman.ip ];
      defaultText = lib.literalExpression "[ configVars.networking.subnets.barliman.ip ]";
      description = "Addresses the agent may log in from: the agent host's.";
    };

    groups = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "media" ];
      description = ''
        Extra groups, for data the agents should reach on this host. A group
        gives whatever the group has: if its files are group-writable, the
        agent can change them, so prefer `writablePaths` for write access to
        a specific place. Root-equivalent groups are refused.
      '';
    };

    writablePaths = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "/srv/downloads/agent-staging" ];
      description = ''
        Directories created (if missing) and owned by the account, mode 0750,
        group the account's own: places it may write, such as a staging area
        next to data it may only read. Each is created only once the
        filesystem holding it is mounted, so paths on `nofail` disks are safe.
      '';
    };

    outbox = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "/srv/agent-outbox";
      description = ''
        Directory for finished work the agent hands to a person: owned and
        written by the account, readable by `outboxGroup` (setgid, so new
        files get that group). Unlike /tmp it can be on storage that survives
        a reboot. Created like `writablePaths`.
      '';
    };

    outboxGroup = lib.mkOption {
      type = lib.types.str;
      default = "users";
      description = "Group that may read `outbox`.";
    };

    allowLimitedAccess = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Allow the limited-access group in `groups`.";
    };

    uid = lib.mkOption {
      type = lib.types.nullOr lib.types.int;
      default = null;
      example = 1100;
      description = "Fixed uid for the account (needed for `jobMemoryMax`, which caps its user slice by uid).";
    };

    persistentJobs = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = ''
        Let the account run jobs that outlive its SSH session, as user units
        (`systemd-run --user --unit=<name> ...`; status and logs with
        `systemctl --user` and `journalctl --user`), by enabling lingering.
        For work longer than an agent's card, such as training a model. Off
        by default: elsewhere nothing the agent starts survives its session.
      '';
    };

    lemonadeHost = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "bill";
      description = ''
        Give the account a Lemonade model server to call: an env file at
        /run/secrets/rendered/agent-lemonade.env, readable by it alone, with
        LEMONADE_BASE_URL (this host's Lemonade, OpenAI-compatible) and
        LEMONADE_API_KEY (the regular key, not the admin one). For jobs that
        generate with the homelab's models rather than load their own. The
        regular key also allows pulling, deleting, loading and unloading
        models; the agents' instructions say not to.
      '';
    };

    lemonadeEnv = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      example = {
        WRITER_MODEL = "Some-Model-GGUF";
      };
      description = ''
        More variables for that env file, such as the models a job should ask
        for, so a job doesn't name a model this configuration has since
        dropped. Not for secrets. Needs `lemonadeHost`.
      '';
    };

    jobMemoryMax = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "64G";
      description = ''
        MemoryMax for everything the account runs (its user slice), so its
        jobs leave room for the host's own services. Needs `uid`. On hosts
        whose GPU shares system memory, GPU allocations may not be charged to
        the cgroup, so this bounds the CPU side of a job, not all of it.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = !lib.any (g: lib.elem g rootEquivalentGroups) cfg.groups;
        message = "services.agent-target.groups: ${lib.concatStringsSep ", " (lib.intersectLists rootEquivalentGroups cfg.groups)} would make the agent account root (or able to read what root can).";
      }
      {
        assertion = cfg.allowLimitedAccess || !lib.any (g: lib.elem g limitedAccessGroups) cfg.groups;
        message = "services.agent-target.groups includes the limited-access group; set allowLimitedAccess = true if that is intended.";
      }
      {
        # The main user's login keys are every file under its keys/ directory
        # (hosts/common/users/<user>/default.nix). The agent key once sat
        # there, and logged in as that user - who has sudo - on every host.
        assertion =
          !lib.elem agentKey (
            map (
              k: lib.removeSuffix "\n" k
            ) config.users.users.${configVars.username}.openssh.authorizedKeys.keys
          );
        message = "services.agent-target: the agent key is also a login key for ${configVars.username}, which would give the agents that account (and its sudo). Keep the key out of hosts/common/users/${configVars.username}/keys/.";
      }
      {
        assertion = cfg.jobMemoryMax == null || cfg.uid != null;
        message = "services.agent-target.jobMemoryMax needs services.agent-target.uid (the cap applies to user-<uid>.slice).";
      }
      {
        assertion = cfg.lemonadeEnv == { } || cfg.lemonadeHost != null;
        message = "services.agent-target.lemonadeEnv needs services.agent-target.lemonadeHost.";
      }
      {
        assertion = config.services.openssh.enable;
        message = "services.agent-target needs services.openssh on this host.";
      }
    ];

    users.groups.${cfg.user} = { };
    users.users.${cfg.user} = {
      isNormalUser = true;
      group = cfg.user;
      extraGroups = cfg.groups;
      home = cfg.home;
      createHome = true;
      homeMode = "700";
      uid = lib.mkIf (cfg.uid != null) cfg.uid;
      openssh.authorizedKeys.keys = [
        "${keyOptions} ${agentKey}"
      ];
      # No user services unless persistentJobs (see the header and the same
      # setting in agent-worker.nix).
      linger = cfg.persistentJobs;
    };

    # Use the Nix daemon without being trusted, so the agents can take a
    # missing tool from nixpkgs for one command (`nix shell nixpkgs#foo`).
    # Core allows only @wheel; this list merges with it. Untrusted users
    # can't change substituters or other daemon settings.
    nix.settings.allowed-users = [ cfg.user ];

    # openssh.nix sets AllowGroups with lib.mkDefault [ "wheel" ]: defining it
    # at the same priority merges the lists instead of replacing them (which
    # would lock out every wheel user). AllowUsers merges normally.
    services.openssh.settings.AllowGroups = lib.mkDefault [ cfg.user ];
    services.openssh.settings.AllowUsers = map (ip: "${cfg.user}@${ip}") cfg.allowFrom;

    # The regular Lemonade key, shared by every Lemonade host (lemonade.nix).
    sops.secrets."homelab/lemonade/api-key" = lib.mkIf (cfg.lemonadeHost != null) { };
    sops.templates."agent-lemonade.env" = lib.mkIf (cfg.lemonadeHost != null) {
      owner = cfg.user;
      content = ''
        LEMONADE_BASE_URL=http://${
          configVars.networking.subnets.${cfg.lemonadeHost}.ip
        }:${toString configVars.networking.ports.tcp.lemonade}/api/v1
        LEMONADE_API_KEY=${config.sops.placeholder."homelab/lemonade/api-key"}
        ${lib.concatStringsSep "\n" (lib.mapAttrsToList (name: value: "${name}=${value}") cfg.lemonadeEnv)}
      '';
    };

    systemd.slices = lib.mkIf (cfg.jobMemoryMax != null) {
      "user-${toString cfg.uid}" = {
        overrideStrategy = "asDropin";
        sliceConfig.MemoryMax = cfg.jobMemoryMax;
      };
    };

    # A service per path rather than tmpfiles: RequiresMountsFor waits for the
    # disk the path is on, so a path on a `nofail` disk that isn't mounted is
    # skipped instead of being created on the root filesystem underneath it.
    systemd.services =
      lib.listToAttrs (
        lib.imap0 (
          i: path:
          lib.nameValuePair "agent-target-path-${toString i}" {
            description = "Writable directory for the agent account: ${path}";
            wantedBy = [ "multi-user.target" ];
            unitConfig.RequiresMountsFor = [ path ];
            serviceConfig = {
              Type = "oneshot";
              RemainAfterExit = true;
            };
            script = "install -d -m 0750 -o ${cfg.user} -g ${cfg.user} ${lib.escapeShellArg path}";
          }
        ) cfg.writablePaths
      )
      // lib.optionalAttrs (cfg.outbox != null) {
        agent-target-outbox = {
          description = "Finished work the agent account hands over: ${cfg.outbox}";
          wantedBy = [ "multi-user.target" ];
          unitConfig.RequiresMountsFor = [ cfg.outbox ];
          serviceConfig = {
            Type = "oneshot";
            RemainAfterExit = true;
          };
          script = "install -d -m 2750 -o ${cfg.user} -g ${cfg.outboxGroup} ${lib.escapeShellArg cfg.outbox}";
        };
      };
  };
}
