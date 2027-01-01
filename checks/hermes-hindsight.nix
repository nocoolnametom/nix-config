{ inputs, pkgs }:
let
  lib = pkgs.lib;
  osConfig = inputs.self.nixosConfigurations.barliman.config;
  cfg = osConfig.services.hermes-agent;
  common = import (inputs.hermes-agent + /nix/moduleCommon.nix) { inherit lib; };
  package = common.effectivePackage cfg;
  profiles = [
    "researcher"
    "worker"
    "lead"
    "retro"
  ];
  otherProfiles = [
    "builder"
    "qa"
    "tester"
    "lab"
  ];
  documents = lib.filterAttrs (
    name: _:
    name == "hindsight/config.json"
    || lib.hasPrefix "plugins/hindsight/" name
    || lib.any (
      profile:
      name == "profiles/${profile}/config.yaml"
      || name == "profiles/${profile}/hindsight/config.json"
      || lib.hasPrefix "profiles/${profile}/plugins/hindsight/" name
    ) profiles
    || lib.any (profile: name == "profiles/${profile}/config.yaml") otherProfiles
  ) cfg.hermesHomeFiles;
  tree = common.mkDocumentTree { inherit pkgs documents; };
  cli = lib.findFirst (
    p: (p.name or "") == "hermes"
  ) (throw "Hermes CLI wrapper missing") osConfig.environment.systemPackages;
  lemonade = osConfig.hardware.amd-npu.lemonade;
  hindsightEnv = osConfig.services.hindsight.extraEnvironment;
  planningModel = hindsightEnv.HINDSIGHT_API_LLM_MODEL;
  rerankerModel = hindsightEnv.HINDSIGHT_API_RERANKER_COHERE_MODEL;
  recipeName =
    id: if lib.hasPrefix "user." id || lib.hasPrefix "builtin." id then id else "builtin.${id}";
  planningCtx =
    lemonade.recipeOptions.${recipeName planningModel}.ctx_size
    or lemonade.customModels.${lib.removePrefix "user." planningModel}.recipe_options.ctx_size;
in
assert cfg.settings.memory.provider == "hindsight";
assert lib.all (
  profile:
  lib.all (
    name:
    !(lib.hasPrefix "profiles/${profile}/plugins/hindsight/" name)
    && name != "profiles/${profile}/hindsight/config.json"
  ) (builtins.attrNames cfg.hermesHomeFiles)
) otherProfiles;
# The planning model has room for consolidation prompts, whether the context is
# set by hindsight.nix (a built-in model) or by the model's own catalog entry.
assert planningCtx >= 32768;
# One long memory must not fail a whole recall (llama-server's default is 512).
assert lib.hasInfix "-ub 8192" lemonade.recipeOptions.${recipeName rerankerModel}.llamacpp_args;
assert lib.all
  (
    file:
    builtins.elem file osConfig.systemd.services.hermes-agent.restartTriggers
    && builtins.elem file osConfig.systemd.services.hermes-backend.restartTriggers
  )
  (
    builtins.attrValues (
      lib.filterAttrs (
        name: _: !(lib.any (profile: name == "profiles/${profile}/config.yaml") otherProfiles)
      ) documents
    )
  );
pkgs.runCommand "hermes-hindsight-check" { } ''
  export HOME="$TMPDIR/home"
  export HERMES_HOME="$HOME/.hermes"
  mkdir -p "$HERMES_HOME"
  cp -r ${tree}/. "$HERMES_HOME/"
  chmod -R u+w "$HERMES_HOME"
  printf 'memory:\n  provider: hindsight\n' > "$HERMES_HOME/config.yaml"
  # The command starts Hermes through a small script that sets the umask.
  launcher=$(grep -oE '/nix/store/[^ ]+-hermes-umask' ${cli}/bin/hermes | head -n 1)
  grep -F '${package}/bin/hermes' "$launcher"

  ${package.hermesVenv}/bin/python - <<'PY'
  import json
  import os
  from pathlib import Path
  from urllib.parse import urlsplit

  from hermes_cli.web_server_memory import _discover_memory_provider_statuses
  from hermes_constants import set_hermes_home_override, reset_hermes_home_override
  from plugins.memory import find_provider_dir, load_memory_provider
  import hindsight_client
  import yaml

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
      for name in ("builder", "qa", "tester", "lab"):
          profile_home = home / "profiles" / name
          profile_config = yaml.safe_load((profile_home / "config.yaml").read_text())
          assert profile_config.get("memory", {}).get("provider") != "hindsight"
      for name, bank in {
          "researcher": "hermes-researcher",
          "worker": "hermes-worker",
          "lead": "hermes-build-team",
          "retro": "hermes-build-team",
      }.items():
          profile_home = home / "profiles" / name
          profile_config = yaml.safe_load((profile_home / "config.yaml").read_text())
          assert profile_config["memory"]["provider"] == "hindsight"
          assert "memory" in profile_config["platform_toolsets"]["cli"]
          token = set_hermes_home_override(profile_home)
          try:
              assert find_provider_dir("hindsight") == profile_home / "plugins" / "hindsight"
              status = next(row for row in _discover_memory_provider_statuses() if row["name"] == "hindsight")
              assert status["status"] == "ready", status
              provider = load_memory_provider("hindsight", register_skills=False)
              assert provider is not None and provider is not main
              provider.initialize("check-" + name, agent_context="kanban" if name in ("lead", "retro") else "primary")
              try:
                  assert provider._bank_id == bank, provider._bank_id
                  assert provider._bank_id != main._bank_id
                  assert provider._api_url == main._api_url
                  if name in ("lead", "retro"):
                      assert provider._auto_retain == (name == "retro")
                      assert provider._writes_disabled == (name == "lead")
                      tool_names = {tool["name"] for tool in provider.get_tool_schemas()}
                      assert "hindsight_recall" in tool_names
                      assert ("hindsight_retain" in tool_names) == (name == "retro")
              finally:
                  provider.shutdown()
          finally:
              reset_hermes_home_override(token)
  finally:
      main.shutdown()
  PY
  touch "$out"
''
