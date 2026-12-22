###############################################################################
#
#  Plasma 6 without a display manager
#
#  For machines that mostly run headless (GPU compute, containers) but keep a
#  desktop for the odd occasion. Nothing graphical starts at boot: the console
#  shows a plain text login, and Plasma (Wayland) only starts when someone
#  logs in on a virtual terminal and runs `start-kde`. Logging out of Plasma
#  drops back to that shell.
#
#  Don't combine with a display manager module (sddm.nix, gnome.nix, ...).
#
###############################################################################
{ pkgs, lib, ... }:
let
  startKde = pkgs.writeShellScriptBin "start-kde" ''
    case "$(tty)" in
      /dev/tty*) ;;
      *)
        echo "start-kde: run this from a text console (Ctrl+Alt+F1..F6), not over SSH or inside a terminal." >&2
        exit 1
        ;;
    esac
    # Plasma's own launcher wrapper: starts a D-Bus session only if the login
    # didn't already provide one, then the Wayland session.
    exec ${pkgs.kdePackages.plasma-workspace}/libexec/plasma-dbus-run-session-if-needed \
      ${pkgs.kdePackages.plasma-workspace}/bin/startplasma-wayland "$@"
  '';
in
{
  services.desktopManager.plasma6.enable = true;
  services.xserver.enable = lib.mkDefault false;
  services.displayManager.enable = lib.mkForce false;

  # Qt applications should use KDE's platform theme rather than qt5ct (see
  # hosts/common/optional/plasma6.nix for the full rationale); kept explicit
  # here so both Plasma modules set the same value.
  qt = {
    enable = true;
    platformTheme = "kde";
  };

  environment.sessionVariables.NIXOS_OZONE_WL = lib.mkDefault "1";
  environment.systemPackages = [
    startKde
    pkgs.unstable.kwi
  ];

  # Konsole is removed from the built system, not just hidden. Kwi's desktop
  # file declares X-KDE-Shortcuts=Ctrl+Alt+T, so kglobalacceld picks it up
  # as the launch shortcut once Konsole's own registration is gone.
  environment.plasma6.excludePackages = [ pkgs.kdePackages.konsole ];

  # Default terminal for KDE integrations such as Dolphin's "Open Terminal
  # Here". This host has no plasma-manager config, so the system-wide XDG
  # default is used; a user's own kdeglobals would take precedence over it.
  environment.etc."xdg/kdeglobals".text = ''
    [General]
    TerminalApplication=kwi
    TerminalService=org.kde.kwi.desktop
  '';

  # Shown above the console login prompt (not over SSH).
  services.getty.helpLine = lib.mkAfter ''

    No desktop runs at boot. To use KDE Plasma: log in here and run `start-kde`.
  '';
}
