{
  config,
  lib,
  pkgs,
  ...
}:
let
  allKernelModules = config.boot.initrd.kernelModules ++ config.boot.kernelModules;
  # nvidia.nix sets services.xserver.videoDrivers = ["nvidia"]
  hasNvidia = builtins.elem "nvidia" config.services.xserver.videoDrivers;
  # hardware.amdgpu.initrd.enable adds "amdgpu" to initrd kernel modules,
  # so checking kernel modules covers both explicit and declarative AMD configs
  hasAmd = builtins.elem "amdgpu" allKernelModules;
  hasIntel = builtins.elem "i915" allKernelModules;
in
{
  # nixos-unstable (since 2026-11-26) ships a single `nvtop` built for every GPU
  # family; `nvtopPackages.*` are now warning aliases to it. It no longer pulls
  # in CUDA (NVIDIA support only adds the driver runpath), so no per-vendor
  # selection is needed. Stable nixpkgs (26.11) has no `nvtop` attribute yet,
  # so keep the per-vendor packages as the fallback there.
  environment.systemPackages =
    if pkgs ? nvtop then
      lib.optionals (hasNvidia || hasAmd || hasIntel) [ pkgs.nvtop ]
    else
      lib.optionals hasNvidia [ pkgs.nvtopPackages.nvidia ] # pulls in CUDA; guard with videoDrivers check
      ++ lib.optionals hasAmd [ pkgs.nvtopPackages.amd ]
      ++ lib.optionals hasIntel [ pkgs.nvtopPackages.intel ];
}
