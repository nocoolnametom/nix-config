{
  lib,
  python3,
  writeShellApplication,
  writeText,
}:

# Headless WireGuard config generator for Proton VPN, built on Proton's own
# client library (proton-vpn-api-core). Signs in with a stored password, keeps
# a persistent WireGuard key whose certificate it renews, and picks a live
# server from the API's server list. See the script's docstring for details.
let
  # proton-core used to need its password truncated to bcrypt's 72-byte limit
  # here (bcrypt >= 5 raises instead of silently truncating). Upstream now does
  # that itself (proton/session/srp/util.py, MAX_BCRYPT_PASSWORD_BYTES), so the
  # local override was dropped on 2026-11-30 once its --replace-fail stopped matching.
  python = python3.withPackages (
    ps: with ps; [
      proton-vpn-api-core
      pyotp
      packaging # imported by proton-vpn-api-core but not propagated by it
      distro
    ]
  );
in
writeShellApplication {
  name = "proton-wg-confgen";

  runtimeInputs = [ python ];

  text = ''
    exec ${python.interpreter} ${writeText "proton-wg-confgen.py" (builtins.readFile ./proton-wg-confgen.py)} "$@"
  '';

  meta = {
    description = "Generate WireGuard configurations for Proton VPN servers without the desktop client";
    license = lib.licenses.mit;
    platforms = lib.platforms.linux;
    mainProgram = "proton-wg-confgen";
  };
}
