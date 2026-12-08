{ inputs, pkgs }:
let
  lib = pkgs.lib;
  osConfig = inputs.self.nixosConfigurations.barliman.config;
  cfg = osConfig.services.hermes-agent;
  common = import (inputs.hermes-agent + /nix/moduleCommon.nix) { inherit lib; };
  package = common.effectivePackage cfg;
  documents = lib.filterAttrs (
    name: _:
    name == "hindsight/config.json"
    || lib.hasPrefix "plugins/hindsight/" name
    || name == "profiles/researcher/config.yaml"
    || name == "profiles/researcher/hindsight/config.json"
    || lib.hasPrefix "profiles/researcher/plugins/hindsight/" name
  ) cfg.hermesHomeFiles;
  tree = common.mkDocumentTree { inherit pkgs documents; };
  cli = lib.findFirst (
    p: (p.name or "") == "hermes"
  ) (throw "Hermes CLI wrapper missing") osConfig.environment.systemPackages;
in
assert cfg.settings.memory.provider == "hindsight";
assert
  osConfig.hardware.amd-npu.lemonade.recipeOptions."builtin.${osConfig.services.hindsight.extraEnvironment.HINDSIGHT_API_LLM_MODEL}".ctx_size
  >= 32768;
assert lib.all (
  file:
  builtins.elem file osConfig.systemd.services.hermes-agent.restartTriggers
  && builtins.elem file osConfig.systemd.services.hermes-backend.restartTriggers
) (builtins.attrValues documents);
pkgs.runCommand "hermes-hindsight-check" { } ''
  export HOME="$TMPDIR/home"
  export HERMES_HOME="$HOME/.hermes"
  mkdir -p "$HERMES_HOME"
  cp -r ${tree}/. "$HERMES_HOME/"
  chmod -R u+w "$HERMES_HOME"
  printf 'memory:\n  provider: hindsight\n' > "$HERMES_HOME/config.yaml"
  grep -F '${package}/bin/hermes' ${cli}/bin/hermes

  ${package.hermesVenv}/bin/python - <<'PY'
  import json
  import os
  from pathlib import Path
  from urllib.parse import urlsplit

  from hermes_cli.web_server_memory import _discover_memory_provider_statuses
  from hermes_constants import set_hermes_home_override, reset_hermes_home_override
  from plugins.memory import find_provider_dir, load_memory_provider
  import hindsight_client

  home = Path(os.environ["HERMES_HOME"])
  provider_dir = find_provider_dir("hindsight")
  assert provider_dir == home / "plugins" / "hindsight", provider_dir
  assert "class Hindsight" in (provider_dir / "__init__.py").read_text()
  assert "hindsight" in (provider_dir / "plugin.yaml").read_text()
  config = json.loads((home / "hindsight" / "config.json").read_text())
  assert config["mode"] == "local_external", config
  assert urlsplit(config["api_url"]).port == ${toString osConfig.services.hindsight.port}, config
  provider = next(row for row in _discover_memory_provider_statuses() if row["name"] == "hindsight")
  assert provider["status"] == "ready", provider
  main = load_memory_provider("hindsight", register_skills=False)
  assert main is not None
  main.initialize("check-main")
  try:
      profile_home = home / "profiles" / "researcher"
      token = set_hermes_home_override(profile_home)
      try:
          assert find_provider_dir("hindsight") == profile_home / "plugins" / "hindsight"
          status = next(row for row in _discover_memory_provider_statuses() if row["name"] == "hindsight")
          assert status["status"] == "ready", status
          researcher = load_memory_provider("hindsight", register_skills=False)
          assert researcher is not None and researcher is not main
          researcher.initialize("check-researcher")
          try:
              assert researcher._bank_id == "hermes-researcher", researcher._bank_id
              assert researcher._bank_id != main._bank_id
              assert researcher._api_url == main._api_url
          finally:
              researcher.shutdown()
      finally:
          reset_hermes_home_override(token)
  finally:
      main.shutdown()
  PY
  touch "$out"
''
