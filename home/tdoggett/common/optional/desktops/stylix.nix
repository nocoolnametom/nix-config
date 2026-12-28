# Stylix overrides for desktop hosts (pangolin11, smeagol).
#
# Stylix's Home Manager Qt target auto-enables whenever the HM configuration
# can see the NixOS configuration (home-manager passes nixosConfig through
# extraSpecialArgs), and it defaults to the qtct platform theme. That sets
# QT_QPA_PLATFORMTHEME=qt5ct in the user session, which would override the
# system-level qt.platformTheme = "kde" set by hosts/common/optional/plasma6.nix.
# Plasma hosts must keep the kde platform theme and Kwi as terminal, so the
# Stylix Qt target is disabled here; the system Qt/KDE configuration owns Qt
# theming instead. The KDE target is kept off too: the NixOS-side config
# (plasma-manager's kdeglobals + system kdeglobals) owns kdeglobals; the
# platform theme is set by the plasma6.nix host config.
#
# Note Home Manager itself is not enabled for stylix (the system module sets
# stylix.homeManagerIntegration.followSystem = false), so this file's only
# live effect is the documented qt-target disable.
{
  ...
}:
{
  stylix.targets.qt.enable = false;
}
