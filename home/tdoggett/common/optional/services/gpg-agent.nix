{
  config,
  pkgs,
  lib,
  ...
}:
{
  services.gpg-agent = {
    enable = true;
    enableSshSupport = lib.mkDefault true; # Use GPG agent for SSH authentication; set false on headless machines
    enableExtraSocket = true; # Needed for agent forwarding
    maxCacheTtl = 34560000; # ~400 days
    defaultCacheTtl = 34560000; # ~400 days
    defaultCacheTtlSsh = 34560000; # ~400 days for SSH keys
    maxCacheTtlSsh = 34560000; # ~400 days for SSH keys
    pinentry.package = lib.mkDefault pkgs.pinentry-qt; # Override to pinentry-tty on headless machines
  };

  # gcr's ssh-agent (which would claim SSH_AUTH_SOCK) is turned off at the NixOS
  # level in hosts/common/users/tdoggett/default.nix. Don't override its unit here:
  # an override with only an empty WantedBy is written as an empty unit file, which
  # systemd treats as masked. On boot the activation then fails to start the masked
  # socket and gives up before starting sops-nix.service, so no home secrets.

  # Only point SSH_AUTH_SOCK at gpg-agent when it's actually handling SSH.
  # On headless machines (enableSshSupport = false), ssh-agent.nix sets its own socket.
  systemd.user.sessionVariables = lib.mkIf config.services.gpg-agent.enableSshSupport {
    SSH_AUTH_SOCK = "\${XDG_RUNTIME_DIR}/gnupg/S.gpg-agent.ssh";
  };
  home.sessionVariables = lib.mkIf config.services.gpg-agent.enableSshSupport {
    SSH_AUTH_SOCK = "$XDG_RUNTIME_DIR/gnupg/S.gpg-agent.ssh";
  };
}
