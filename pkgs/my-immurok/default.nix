{
  lib,
  rustPlatform,
  fetchFromGitHub,
  pkg-config,
  glib,
  wrapGAppsHook4,
  makeWrapper,
  gobject-introspection,
  dbus,
  gtk4,
  libadwaita,
  linux-pam,
  libnotify,
  python3,
}:

# immurok: Bluetooth LE fingerprint authenticator. Builds the Linux companion
# from source: the daemon, CLI/TUI (immurok-cli, imk), session agent, GTK
# settings app, PAM module, and the two Python helpers the binaries look for
# next to themselves.
#
# Named my-immurok so it can't clash with an official package later. Use it
# through modules/nixos/my-immurok.nix: the daemon needs a system user, a
# D-Bus policy for BlueZ and a polkit rule.
#
# Not installed: immurok-pam-helper and its polkit action. That helper edits
# /etc/pam.d through pkexec, which NixOS generates; the module declares the
# PAM lines instead.
let
  # ble-notify-helper.py: BLE notifications over D-Bus (run by the daemon)
  bleHelperPython = python3.withPackages (ps: [ ps.dbus-fast ]);
  # immurok-auth-dialog: GTK 4 / libadwaita fingerprint prompt
  dialogPython = python3.withPackages (ps: [ ps.pygobject3 ]);
in
rustPlatform.buildRustPackage (finalAttrs: {
  pname = "my-immurok";
  version = "0.9.4";

  src = fetchFromGitHub {
    owner = "immurok";
    repo = "app-linux-rs";
    tag = "v${finalAttrs.version}";
    hash = "sha256-DyPXYTilZvw3XYPZTerdHP2q3uWNXGm2MAXv5BkotNg=";
  };

  cargoHash = "sha256-iohheKYsPlw+LuZVz+900Adbr22RM4/Yqtn6K2d3oSA=";

  nativeBuildInputs = [
    pkg-config
    glib # glib-compile-resources, for immurok-gui's build.rs
    wrapGAppsHook4
    gobject-introspection
    makeWrapper
  ];

  buildInputs = [
    dbus
    gtk4
    libadwaita
    linux-pam
  ];

  # Asserts PID 1 belongs to another user; in the build sandbox's PID
  # namespace, PID 1 is the build itself.
  checkFlags = [ "--skip=tty::tests::pid_1_is_not_mine" ];

  # The PAM module is plain C, outside the cargo workspace
  postBuild = ''
    $CC -fPIC -Wall -Wextra -O2 -shared -o pam/pam_immurok.so pam/pam_immurok.c -lpam
  '';

  # Wrapped by hand below: the GTK wrapper only belongs on the GUI programs.
  dontWrapGApps = true;

  postInstall = ''
    install -Dm755 pam/pam_immurok.so $out/lib/security/pam_immurok.so

    # The daemon and session agent look for these next to their own binary
    install -Dm755 scripts/ble-notify-helper.py $out/bin/ble-notify-helper.py
    install -Dm755 scripts/immurok-auth-dialog $out/bin/immurok-auth-dialog
    substituteInPlace $out/bin/immurok-auth-dialog \
      --replace-fail '#!/usr/bin/python3' '#!${dialogPython.interpreter}'

    # D-Bus: the system-bus policy letting the `immurok` user talk to BlueZ
    # (picked up through services.dbus.packages), and the settings app's
    # session-bus activation file
    install -Dm644 packaging/dbus/immurok.conf $out/share/dbus-1/system.d/immurok.conf
    install -Dm644 packaging/com.immurok.Settings.service -t $out/share/dbus-1/services
    substituteInPlace $out/share/dbus-1/services/com.immurok.Settings.service \
      --replace-fail /usr/bin/immurok-gui $out/bin/immurok-gui

    install -Dm644 packaging/com.immurok.Settings.desktop -t $out/share/applications
    for d in packaging/icons/hicolor/*/apps; do
      install -Dm644 $d/com.immurok.Settings.png \
        $out/share/icons/hicolor/$(basename $(dirname $d))/apps/com.immurok.Settings.png
    done
  '';

  postFixup = ''
    # The daemon runs `python3 ble-notify-helper.py` and `loginctl` from PATH
    wrapProgram $out/bin/immurok-daemon --prefix PATH : ${lib.makeBinPath [ bleHelperPython ]}
    # The session agent shows notifications with notify-send
    wrapProgram $out/bin/immurok-session-agent --prefix PATH : ${lib.makeBinPath [ libnotify ]}
    wrapGApp $out/bin/immurok-gui
    wrapGApp $out/bin/immurok-auth-dialog
  '';

  meta = {
    description = "Companion daemon, CLI, settings app and PAM module for the immurok Bluetooth fingerprint key";
    homepage = "https://github.com/immurok/app-linux-rs";
    changelog = "https://github.com/immurok/app-linux-rs/blob/v${finalAttrs.version}/CHANGELOG.md";
    license = lib.licenses.asl20;
    platforms = lib.platforms.linux;
    mainProgram = "imk";
  };
})
