{
  inputs,
  hostBase,
  config,
  configVars,
  lib,
  ...
}:
{
  # pnpm-9.15.9 is marked insecure (CVEs in pnpm itself) but is a build-time dep
  # of ntfy-sh. Remove once nixpkgs-unstable updates pnpm to a patched version.
  nixpkgs.config.permittedInsecurePackages = [ "pnpm-9.15.9" ];

  nix = {
    # This will add each flake input as a registry
    # To make nix3 commands consistent with your flake.
    # `nixpkgs` is pointed at this host's own base (see hostBase in flake.nix), so on
    # an unstable host `nix shell nixpkgs#foo` and `<nixpkgs>` give unstable packages.
    registry = lib.mkForce (
      lib.mapAttrs (_: value: { flake = value; }) (inputs // { nixpkgs = hostBase.nixpkgs; })
    );

    # This will add your inputs to the system's legacy channels
    # Making legacy nix commands consistent as well, awesome!
    nixPath = lib.mkForce (
      lib.mapAttrsToList (key: value: "${key}=${value.to.path}") config.nix.registry
    );

    settings = {
      # See https://jackson.dev/post/nix-reasonable-defaults/
      connect-timeout = 5;
      log-lines = 25;
      min-free = 128000000; # 128MB
      max-free = 1000000000; # 1GB

      # You can override the default download buffer size in a host default config.
      # example of 64MB, the original default:
      # nix.settings.download-buffer-size = 67108864;
      download-buffer-size = lib.mkDefault 536870912; # 512MB

      experimental-features = [
        "nix-command"
        "flakes"
      ];

      # Use the Community Caches
      # Uncomment the nixos-raspberrypi cache if you are using the nixos-raspberrypi input in the main flake.nix
      substituters = [
        "https://ai.cachix.org"
        "https://cache.nixos-cuda.org"
        "https://nix-community.cachix.org"
        "https://nix-amd-ai.cachix.org"
        "https://numtide.cachix.org"
        "https://cache.thalheim.io"
      ];
      trusted-substituters = [
        "https://ai.cachix.org"
        "https://cache.nixos-cuda.org"
        "https://nix-community.cachix.org"
        "https://nix-amd-ai.cachix.org"
        "https://numtide.cachix.org"
        "https://cache.thalheim.io"
      ];
      trusted-public-keys = [
        "ai.cachix.org-1:N9dzRK+alWwoKXQlnn0H6aUx0lU/mspIoz8hMvGvbbc="
        "cache.nixos-cuda.org:74DUi4Ye579gUqzH4ziL9IyiJBlDpMRn9MBN8oNan9M="
        "nix-community.cachix.org-1:mB9FSh9qf2dCimDSUo8Zy7bkq5CX+/rkCWyvRCYg3Fs="
        "nix-amd-ai.cachix.org-1:F4OU4vw/lV2oiG6SBHZ+nqjl4EFJuqI4X9A7pvaBmhQ="
        "numtide.cachix.org-1:2ps1kLBUWjxIneOy1Ik6cQjb41X0iXVXeHigGmycPPE="
        "cache.thalheim.io-1:R7msbosLEZKrxk/lKxf9BTjOOH7Ax3H0Qj0/6wiHOgc="
      ];
      trusted-users = [
        "root"
        configVars.username
        "@wheel"
      ];
      warn-dirty = false;
    };

  };

}
