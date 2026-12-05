# Temporary: every llama.cpp on a Lemonade host built from nixpkgs master's
# llama-cpp source (pkgs.bleeding), for model architectures newer than the
# usual builds know (Qwen 4, build 12969+, needs llama.cpp v1.1.1 = b12977).
#
# Two different llama.cpp builds are covered:
#   * the system one (llama-cpp.nix, the CLI tools in PATH): master's package
#     as is, with the same Vulkan-only overrides as that module's default;
#   * the ones Lemonade launches (nix-amd-ai's ROCm and Vulkan backends).
#     nix-amd-ai builds those against its own pinned nixpkgs and pins
#     llama.cpp's source itself, so a nixpkgs update never reaches them. Only
#     the source and the build number baked into `--version` change here; the
#     ROCm toolchain, target list, Vulkan driver and no-web-UI patching stay
#     nix-amd-ai's. These compile locally (no cache has them); the ROCm one
#     takes a while.
#
# Import it next to llama-cpp.nix on a host that also runs nix-amd-ai. Drop it
# once nixos-26.11's llama-cpp and nix-amd-ai's pin both reach the version
# needed (home/tdoggett/common/optional/services/qwen4-watch.nix
# reports each).
{
  lib,
  pkgs,
  ...
}:
let
  bleeding = pkgs.bleeding.llama-cpp;
  numberFlag = "-DLLAMA_BUILD_NUMBER:STRING=";
  commitFlag = "-DLLAMA_BUILD_COMMIT:STRING=";
  bleedingFlag =
    prefix: lib.findFirst (lib.hasPrefix prefix) (throw "${prefix} missing") bleeding.cmakeFlags;
  buildNumber = lib.removePrefix numberFlag (bleedingFlag numberFlag);

  # nix-amd-ai versions its builds by build number (Lemonade reads them as
  # "b<version>"), so keep that convention.
  onBleedingSource =
    pkg:
    pkg.overrideAttrs (old: {
      version = buildNumber;
      __intentionallyOverridingVersion = true;
      inherit (bleeding) src;
      cmakeFlags = map (
        flag:
        if lib.hasPrefix numberFlag flag then
          bleedingFlag numberFlag
        else if lib.hasPrefix commitFlag flag then
          bleedingFlag commitFlag
        else
          flag
      ) old.cmakeFlags;
    });

  # nix-amd-ai's Vulkan backend is a symlinkJoin wrapper (it points the Vulkan
  # loader at its own RADV driver) around the real build in `.unwrapped`:
  # rebuild that and re-point the wrapper at it.
  rewrapped =
    wrapper:
    let
      unwrapped = onBleedingSource wrapper.unwrapped;
    in
    wrapper.overrideAttrs (old: {
      name = "${unwrapped.pname}-${unwrapped.version}";
      inherit (unwrapped) version;
      paths = [ "${unwrapped}" ];
      passthru = old.passthru // {
        inherit unwrapped;
        inherit (unwrapped) src;
      };
    });
in
{
  programs.llama-cpp.package = bleeding.override {
    vulkanSupport = true;
    rocmSupport = false;
    cudaSupport = false;
  };

  hardware.amd-npu = {
    llamaCppRocmPackage = onBleedingSource pkgs.llama-cpp-rocm;
    llamaCppVulkanPackage = rewrapped pkgs.llama-cpp-vulkan;
  };
}
