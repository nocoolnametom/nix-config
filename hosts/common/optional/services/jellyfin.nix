{
  lib,
  config,
  pkgs,
  ...
}:
{
  # Module and package come from the host's own nixpkgs. Up to 26.05 both were
  # pulled from nixos-unstable to get the 12.x series; 26.11 ships 12.x, so
  # that override is gone. A 12.x database cannot go back to 10.11.

  services.jellyfin.enable = lib.mkDefault true;
  services.jellyfin.openFirewall = lib.mkDefault true;

  # NOTE: the NixOS module hardcodes Jellyfin's HTTP port to 8096; it is not an
  # option, so configVars.networking.ports.tcp.jellyfin is only useful to the
  # reverse proxy in front of it.

  # General-audience media group. NOT datadat: that group gates limited-access
  # content, and Jellyfin (which can now index ebooks too) must never be able
  # to list it. `render` and `video` are what let it reach the iGPU.
  users.users.jellyfin.extraGroups = [
    config.users.groups.media.name
    "render"
    "video"
  ];

  # Hardware transcoding via VAAPI / Quick Sync.
  #
  # On the Alder Lake iGPU in the DXP4800 Plus (Pentium Gold 8505) this covers
  # H.264 and HEVC encode+decode. AV1 is decode-only on this generation - an
  # AV1 source transcoding to anything else will still hit the GPU, but
  # transcoding *to* AV1 falls back to CPU and will be miserable.
  hardware.graphics.enable = lib.mkDefault true;
  hardware.graphics.extraPackages = with pkgs; [
    intel-media-driver # iHD - Broadwell and newer
    vpl-gpu-rt # oneVPL runtime, the modern QSV path
    intel-compute-runtime # OpenCL, used for tone mapping
  ];
}
