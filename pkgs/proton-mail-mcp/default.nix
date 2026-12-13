# MCP server for Proton Mail through Proton Mail Bridge's local IMAP/SMTP:
# search, read, move, flag and label mail, and save drafts (stdio).
{
  lib,
  buildNpmPackage,
  fetchFromGitHub,
  nodejs_24,
}:
buildNpmPackage rec {
  pname = "proton-mail-mcp";
  version = "2.0.1";

  src = fetchFromGitHub {
    owner = "sethbang";
    repo = "proton-mail-mcp";
    rev = "v${version}";
    hash = "sha256-M3FekjmHz/Dc4YoAkXAmI6FW4GyaONxrcqt0/3dcBvQ=";
  };

  npmDepsHash = "sha256-aUsdNQRTtmxMymxJ/+1JX3G2ckNK6D+PlblB6/nEr1Q=";
  nodejs = nodejs_24;

  # `prepare` runs tsc; buildNpmPackage's build phase runs it again.
  npmFlags = [ "--ignore-scripts" ];

  meta = {
    description = "MCP server for Proton Mail via Proton Mail Bridge (IMAP/SMTP)";
    homepage = "https://github.com/sethbang/proton-mail-mcp";
    license = lib.licenses.mit;
    mainProgram = "proton-mail-mcp";
    platforms = lib.platforms.unix;
  };
}
