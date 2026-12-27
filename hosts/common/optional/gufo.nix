# Gufo: an inference engine for Strix Halo / Strix Point (gfx1151, gfx1150),
# from its own flake. This only installs the command, so it can be compared with
# llama.cpp on the same model files; no service runs it. Lemonade launches its
# own pinned Gufo, which may be older.
{
  inputs,
  pkgs,
  ...
}:
{
  environment.systemPackages = [
    # `default`, not `release`: the same source, but only this one is in the cache.
    inputs.gufo.packages.${pkgs.stdenv.hostPlatform.system}.default
  ];

  # Without this cache Gufo and its patched ROCm compile here. The first switch
  # that adds it still runs with the old settings, so pass both values by hand
  # then (`--option extra-substituters`, `--option extra-trusted-public-keys`).
  nix.settings = {
    substituters = [ "https://gufo.cachix.org" ];
    trusted-public-keys = [ "gufo.cachix.org-1:rfZe3n4lHINgyoACKzs5EthIZmBNvEyCCtufUpth0PE=" ];
  };
}
