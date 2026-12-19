# arion's NixOS module, with nixpkgs' arion as its package. Import this
# instead of inputs.arion.nixosModules.arion.
#
# The module's default package is `(import <arion> { inherit pkgs; }).arion`,
# whose nix/compat.nix fetches flake-compat with fetchTarball while the host
# config is being evaluated. Without network that fails, even when the tarball
# is already in the Nix store: this Nix keeps fetched tarballs in a per-user
# cache. So every host using arion (feanor, smeagol) failed to evaluate in
# Hermes's agent-worker sandbox, while the other hosts passed (2026-12-19).
# nixpkgs' arion is the same release, has the `eval` the module needs and comes
# from cache.nixos.org.
{
  inputs,
  lib,
  pkgs,
  ...
}:
{
  imports = [ inputs.arion.nixosModules.arion ];
  virtualisation.arion.package = lib.mkDefault pkgs.arion;
}
