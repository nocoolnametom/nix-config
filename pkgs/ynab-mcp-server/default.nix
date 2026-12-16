# MCP server for YNAB ("You Need A Budget") via stdio: read-only by default,
# write tools enabled only when YNAB_ALLOW_WRITES is set by the caller.
{
  lib,
  buildNpmPackage,
  fetchFromGitHub,
  nodejs_24,
}:
buildNpmPackage rec {
  pname = "mcp-server-for-ynab";
  version = "6.2.1";

  src = fetchFromGitHub {
    owner = "oliverames";
    repo = "ynab-mcp-server";
    rev = "ed3435f92e824fc314cb569c84abb5b37a036810";
    hash = "sha256-VAND0COVHozLocWThdsUXUaE5tg8FSGEml3Uor6Ugu8=";
  };

  npmDepsHash = "sha256-5fDOierv0Ta0BEFYMt01MZAYP+tcd/PJVUFMO9agz/8=";
  nodejs = nodejs_24;

  # The package ships no build step (no postinstall/prepare script in the
  # repo); buildNpmPackage's default build phase (`npm run build`) would fail
  # because there is nothing to build. Keep the default pack but skip the
  # build.
  dontBuild = true;

  meta = {
    description = "MCP server for YNAB (read-only by default)";
    homepage = "https://github.com/oliverames/ynab-mcp-server";
    license = lib.licenses.mit;
    mainProgram = "ynab-mcp-server";
    platforms = lib.platforms.linux;
  };
}
