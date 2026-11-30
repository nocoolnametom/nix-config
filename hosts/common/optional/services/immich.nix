{
  config,
  lib,
  configVars,
  ...
}:
{
  # Module and package come from the host's own nixpkgs. Up to 26.05 both were
  # pulled from nixos-unstable (26.05 was stuck on the insecure 2.x series);
  # 26.11 ships the 3.x series, so that override is gone. Immich's database
  # migrates forward, so never point this at an OLDER immich than the host
  # has already run (see modules/nixos/nixpkgs-downgrade-guard.nix).
  services.immich.enable = lib.mkDefault true;
  services.immich.openFirewall = lib.mkDefault true;
  services.immich.host = lib.mkDefault "0.0.0.0";
  services.immich.port = configVars.networking.ports.tcp.immich;
  services.immich.accelerationDevices = lib.mkDefault null;

  # Public traffic arrives via estel's Caddy; trust its X-Forwarded-For so
  # Immich logs and rate-limits real client IPs rather than estel's.
  services.immich.environment.IMMICH_TRUSTED_PROXIES = lib.mkDefault configVars.networking.subnets.estel.ip;

  # VAAPI transcoding and ML on an iGPU (accelerationDevices = null allows
  # all devices; these groups grant the device-node permissions).
  users.users.immich.extraGroups = lib.mkIf config.services.immich.enable [
    "video"
    "render"
  ];
}
