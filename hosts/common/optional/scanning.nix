{ lib, pkgs, ... }:
{
  # SANE - Scanner Access Now Easy
  # Provides hardware support for USB and network document scanners
  # Supports HP OfficeJet and other modern all-in-one printers via AirScan/eSCL
  hardware.sane = {
    enable = true;
    extraBackends = [
      # Not samsung-unified-linux-driver: it ships only CUPS printer files and no
      # SANE backend, so it never added scanning, and since 27.05 the SANE module
      # rejects any extraBackends entry without `passthru.saneBackendNames`.
      pkgs.hplipWithPlugin # HP scanners/printers (OfficeJet, etc.)
      pkgs.sane-airscan # Network/wireless scanner support (AirScan/eSCL)
    ];
  };

  services.udev.packages = [ pkgs.sane-airscan ];
  services.ipp-usb.enable = true; # IPP-over-USB for modern printers

  environment.systemPackages = lib.attrValues {
    inherit (pkgs)
      simple-scan # GUI scanning application (like Windows Scan)
      ;
    # The command-line `scanimage` comes from sane-backends, which hardware.sane
    # already installs. sane-frontends (the old xscanimage GUI) was dropped: it is
    # built on GTK2, which nixos-unstable now marks broken.
  };

  # If your scanner is networked, you might need to open a port
  # networking.firewall.allowedTCPPorts = [ 9100 ];
}
