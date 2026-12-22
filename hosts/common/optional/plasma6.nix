{ pkgs, ... }:
{
  # Enable the Plasma 5 Desktop Environment.
  services.desktopManager.plasma6.enable = true;

  # Qt applications should use KDE's platform theme so they pick up Plasma's
  # integration (colours, fonts, icons) instead of qt5ct's generic settings.
  # nixpkgs' COSMIC desktop-manager module mkDefaults qt.platformTheme to
  # "qt5ct" (pangolin11 enables COSMIC alongside Plasma); a plain assignment
  # here overrides that default. "kde" also adds plasma-integration and
  # friends to the system packages.
  qt = {
    enable = true;
    platformTheme = "kde";
  };

  # Kwi is the terminal on Plasma hosts. Konsole is removed from the built
  # system (not just hidden) via environment.plasma6.excludePackages. Kwi's
  # desktop file declares X-KDE-Shortcuts=Ctrl+Alt+T, so kglobalacceld picks
  # it up as the launch shortcut once Konsole's own registration is gone.
  environment.systemPackages = [ pkgs.unstable.kwi ];
  environment.plasma6.excludePackages = [ pkgs.kdePackages.konsole ];
}
