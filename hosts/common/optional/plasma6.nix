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
}
