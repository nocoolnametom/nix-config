###############################################################################
#
#  Remote Nix builders for NixOS clients (the Darwin equivalent is
#  hosts/common/darwin/optional/nix-remote-builders.nix)
#
#  The nix daemon (root) logs in to each builder as the main user, who is a
#  trusted Nix user everywhere, with the shared nix-builder key: its private
#  half is the sops secret ssh/personal/root_only/nix-builder, its public half
#  hosts/common/users/<user>/keys/id_nixbuilder.pub (authorized on every host).
#
#  Builders are LAN-only. When one is unreachable (away from home, powered
#  off) nix gives up on it after ConnectTimeout and builds locally.
#
###############################################################################
{
  config,
  lib,
  configVars,
  ...
}:
let
  # name (configVars.networking.subnets) -> how much faster than local it is
  builders = {
    bill = {
      speedFactor = 8;
      maxJobs = 16;
    };
  };
  # Never list the machine itself
  remote = lib.filterAttrs (
    name: _: name != config.networking.hostName && configVars.networking.subnets ? ${name}
  ) builders;
  keyPath = "/etc/nix/nix-builder-key";
in
{
  sops.secrets."nix-builder-key" = {
    key = "ssh/personal/root_only/nix-builder";
    mode = "0600";
    owner = "root";
    path = keyPath;
  };

  # Aliases for the daemon's ssh; only these Host names are affected.
  programs.ssh.extraConfig = lib.concatStrings (
    lib.mapAttrsToList (name: _: ''
      Host nix-builder-${name}
        HostName ${configVars.networking.subnets.${name}.ip}
        Port ${toString configVars.networking.ports.tcp.localSsh}
        User ${configVars.username}
        IdentityFile ${keyPath}
        IdentitiesOnly yes
        StrictHostKeyChecking accept-new
        ConnectTimeout 10
    '') remote
  );

  nix.distributedBuilds = remote != { };
  nix.buildMachines = lib.mapAttrsToList (name: b: {
    hostName = "nix-builder-${name}";
    protocol = "ssh-ng";
    systems = [
      "x86_64-linux"
      "i686-linux"
    ];
    sshKey = keyPath;
    inherit (b) speedFactor maxJobs;
    supportedFeatures = [
      "benchmark"
      "big-parallel"
      "kvm"
      "nixos-test"
    ];
  }) remote;
  # Let builders fetch from the binary caches instead of uploading inputs
  nix.settings.builders-use-substitutes = true;
}
