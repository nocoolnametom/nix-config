# Gufo: an inference engine for Strix Halo / Strix Point (gfx1151, gfx1150),
# from its own flake. Installs the command and makes Lemonade's `gufo` recipe
# run this same build.
#
# Upstream Lemonade runs Gufo on Linux only as its own pinned container, which
# is older and mounts nothing but the model's checkpoints, so a LoRA adapter
# named in gufo_args is out of its reach. gufo-lemonade-native.patch makes it
# run the binary in `gufo.rocm_bin` on the host instead, as on Windows.
#
# Use Gufo in place of a llama.cpp server, not beside a busy one: the two
# generating at once with a ROCm job hung bill's GPU (2026-12-28).
{
  config,
  inputs,
  lib,
  pkgs,
  ...
}:
let
  # `default`, not `release`: the same source, but only this one is in the cache.
  gufo = inputs.gufo.packages.${pkgs.stdenv.hostPlatform.system}.default;
in
{
  config = lib.mkMerge [
    {
      environment.systemPackages = [ gufo ];

      # Without this cache Gufo and its patched ROCm compile here. The first switch
      # that adds it still runs with the old settings, so pass both values by hand
      # then (`--option extra-substituters`, `--option extra-trusted-public-keys`).
      nix.settings = {
        substituters = [ "https://gufo.cachix.org" ];
        trusted-public-keys = [ "gufo.cachix.org-1:rfZe3n4lHINgyoACKzs5EthIZmBNvEyCCtufUpth0PE=" ];
      };
    }
    (lib.mkIf config.hardware.amd-npu.enableLemonade {
      # A stable path, as nix-amd-ai does for its own backends: Lemonade keeps
      # the setting in its config.json, where a store path would go stale.
      environment.etc."lemonade/backends/gufo-rocm".source = "${gufo}/bin/gufo";
      hardware.amd-npu.lemonade = {
        settings.gufo.rocm_bin = "/etc/lemonade/backends/gufo-rocm";
        package = pkgs.lemonade.overrideAttrs (old: {
          patches = (old.patches or [ ]) ++ [ ./gufo-lemonade-native.patch ];
        });
      };
    })
  ];
}
