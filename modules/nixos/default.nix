# Add your reusable NixOS modules to this directory, on their own file (https://wiki.nixos.org/wiki/NixOS_modules).
# These should be stuff you would like to share with others, not your personal configurations.
{
  # List your module files here
  # my-module = import ./my-module.nix;
  arion-container-cleanup = import ./arion-container-cleanup.nix;
  arion-prepull = import ./arion-prepull.nix;
  deluge-recovery = import ./deluge-recovery.nix;
  deprecation = import ./deprecation.nix;
  homelab-beszel-agent = import ./homelab-beszel-agent.nix;
  dns-failover = import ./dns-failover.nix;
  failover-redirects = import ./failover-redirects.nix;
  file-fetcher = import ./file-fetcher.nix;
  fmd = import ./fmd.nix;
  hindsight = import ./hindsight.nix;
  kavitan = import ./kavitan.nix;
  maestral = import ./maestral.nix;
  nzbget-to-management = import ./nzbget-to-management.nix;
  oauth2-proxy-multi = import ./oauth2-proxy-multi.nix;
  olla = import ./olla.nix;
  pebble-index-hermes-relay = import ./pebble-index-hermes-relay.nix;
  per-user-vpn = import ./per-user-vpn.nix;
  proton-vpn-netns = import ./proton-vpn-netns.nix;
  repo-path = import ./repo-path.nix;
  rsync-cert-sync = import ./rsync-cert-sync.nix;
  sauronsync = import ./sauronsync.nix;
  sso-provider = import ./sso-provider.nix;
  stash-video-conversion = import ./stash-video-conversion.nix;
  stash-vr-helper = import ./stash-vr-helper.nix;
  mormonsites = import ./mormonsites.nix;
  my-immurok = import ./my-immurok.nix;
  nixpkgs-downgrade-guard = import ./nixpkgs-downgrade-guard.nix;
  systemd-failure-alert = import ./systemd-failure-alert.nix;
  ugreen-nas = import ./ugreen-nas.nix;
  whisparr-eros = import ./whisparr-eros.nix;
  work-block = import ./work-block.nix;
  xhci-recovery = import ./xhci-recovery.nix;
  yubikey = import ./yubikey.nix;
  zsa-udev-rules = import ./zsa-udev-rules.nix;
}
