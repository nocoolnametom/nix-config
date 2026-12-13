{
  lib,
  stdenvNoCC,
  fetchFromGitHub,
  bun,
  makeWrapper,
}:
# A single TypeScript file run by Bun. Its only imports are Bun built-ins
# (bun:sqlite, crypto, fs); package.json lists type definitions only, so
# there are no node_modules to fetch.
stdenvNoCC.mkDerivation {
  pname = "pebble-index-hermes-relay";
  version = "0-unstable-2026-10-01";

  src = fetchFromGitHub {
    owner = "spiffytech";
    repo = "pebble-index-hermes-relay";
    rev = "d39bdb926d31182026856fc16dd56c4e6a304027";
    hash = "sha256-dYOzJ5PMYIrDuBDEiAKSiKWaGBjZngRc10ONtqevrJU=";
  };

  nativeBuildInputs = [ makeWrapper ];

  dontBuild = true;

  installPhase = ''
    runHook preInstall
    install -Dm444 index.ts $out/share/pebble-index-hermes-relay/index.ts
    install -Dm444 LICENSE.md $out/share/doc/pebble-index-hermes-relay/LICENSE.md
    makeWrapper ${lib.getExe bun} $out/bin/pebble-index-hermes-relay \
      --add-flags "run $out/share/pebble-index-hermes-relay/index.ts"
    runHook postInstall
  '';

  meta = {
    description = "Relay that verifies Pebble Index 01 webhook signatures and forwards them to Hermes Agent webhooks";
    homepage = "https://github.com/spiffytech/pebble-index-hermes-relay";
    license = {
      fullName = "Mutualist License v1.2";
      url = "https://codeberg.org/Mutualism/Mutualist-License";
      free = true;
      redistributable = true;
    };
    mainProgram = "pebble-index-hermes-relay";
    platforms = bun.meta.platforms;
  };
}
