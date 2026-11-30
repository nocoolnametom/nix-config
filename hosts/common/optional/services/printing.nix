{ pkgs, ... }:
{
  # Enable CUPS to print documents.
  services.printing.enable = true;
  services.printing.drivers = [
    pkgs.gutenprintBin
    pkgs.hplip
  ];
  services.avahi.enable = true;
  services.avahi.nssmdns4 = true;
  services.avahi.nssmdns6 = true;
  # Replaces the obsolete `services.avahi.publish.enable = true`.
  services.avahi.settings.publish.disable-publishing = false;
  services.avahi.settings.publish.publish-addresses = true;
  services.avahi.settings.publish.publish-workstation = true;
  services.avahi.openFirewall = true; # for a WiFi printer
}
