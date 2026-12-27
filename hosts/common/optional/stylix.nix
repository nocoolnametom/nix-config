# Shared Stylix settings for the GUI hosts (pangolin11, smeagol) and the work
# Mac. Each of those hosts imports this file explicitly; it is not
# auto-imported (see the comment in hosts/common/core/default.nix).
#
# Module shape notes — why this file looks the way it does:
#
# - The module body is a plain attribute set, NOT a top-level `lib.mkMerge`
#   and NOT the old `base // (mkIf ...) // (mkIf ...)` chain.
#   `lib.mkIf`/`lib.mkMerge` return module-system markers
#   (`{_type = "if"; ...}` / `{_type = "merge"; ...}`). With `//`, the last
#   marker's `_type`/`condition`/`content` keys clobber the earlier ones and
#   the base settings are stranded outside `content`; the module system then
#   processes only `content`, so on Linux (condition false) the whole module
#   was dropped — stylix.enable fell back to false — and on Darwin only the
#   Darwin block applied.
#   A top-level `lib.mkMerge` fixes that merge, but its contents are forced
#   during the module system's property push-down walk, and forcing a module
#   argument like `pkgs` there recurses through `config._module.args`
#   (infinite recursion — this bit us once); the same applies to referencing
#   `config` or `pkgs` from `imports`. Platform-conditional values therefore
#   use `lib` helpers inside option values — those are only forced when the
#   option is merged, by which point module arguments resolve fine (the
#   pattern hosts/common/core/sops.nix uses).
{
  hostBase,
  pkgs,
  lib,
  ...
}:
{
  # Stylix modules are loaded in the core/default.nix and
  # darwin/core/default.nix files

  # Home Manager integration is handled via sharedModules in core configs
  stylix.homeManagerIntegration.autoImport = false;
  stylix.homeManagerIntegration.followSystem = false;

  # Stylix - System-wide theming via Home Manager
  # Base configuration that can be overridden per-host
  stylix.enable = lib.mkDefault true;
  stylix.autoEnable = lib.mkDefault true;

  # Font defaults
  # Each `package` must actually provide the family declared in its `name`.
  # The plain sf-pro/sf-mono packages provide "SF Pro Text"/"SF Pro
  # Display"/"SF Mono"; the -nerd packages provide the "…Nerd Font"
  # families. fc-scan on the built packages confirms that sf-pro-nerd
  # provides both "SFProText Nerd Font" and "SFProDisplay Nerd Font" and
  # sf-mono-nerd provides "SFMono Nerd Font".
  stylix.fonts.serif.package = pkgs.appleFonts.sf-pro-nerd;
  stylix.fonts.serif.name = "SFProText Nerd Font";
  stylix.fonts.sansSerif.package = pkgs.appleFonts.sf-pro-nerd;
  stylix.fonts.sansSerif.name = "SFProDisplay Nerd Font";
  stylix.fonts.monospace.package = pkgs.appleFonts.sf-mono-nerd;
  stylix.fonts.monospace.name = "SFMono Nerd Font";
  stylix.fonts.emoji.package = lib.mkDefault pkgs.noto-fonts-color-emoji;
  stylix.fonts.emoji.name = lib.mkDefault "Noto Color Emoji";

  # I tend to use dark themes on Linux machines and light ones on Darwin
  stylix.polarity = lib.mkDefault (if pkgs.stdenv.hostPlatform.isDarwin then "light" else "dark");
  stylix.base16Scheme = lib.mkDefault (
    if pkgs.stdenv.hostPlatform.isDarwin then
      "${hostBase.stylix.inputs.tinted-schemes}/base16/catppuccin-latte.yaml"
    else
      "${hostBase.stylix.inputs.tinted-schemes}/base16/catppuccin-mocha.yaml"
  );
}
