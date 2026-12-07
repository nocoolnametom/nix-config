{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.programs.hermes;

  # Generate a Python script that merges plugin config into Hermes config files
  hermesPluginMerge = pkgs.writeScript "hermes-plugin-merge" ''
    #!${pkgs.python3.withPackages (ps: [ ps.pyyaml ])}/bin/python3
    import sys
    import json
    import yaml
    from pathlib import Path

    config_path = Path(sys.argv[1])
    plugins_enabled = json.loads(sys.argv[2])

    # Read existing config or start with empty dict
    if config_path.exists():
        with open(config_path, 'r') as f:
            config = yaml.safe_load(f) or {}
    else:
        config = {}

    # Update plugins section
    if 'plugins' not in config:
        config['plugins'] = {}
    config['plugins']['auto_apply'] = True
    config['plugins']['enabled'] = plugins_enabled

    # Write back
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with open(config_path, 'w') as f:
        yaml.dump(config, f, default_flow_style=False, sort_keys=False)
    config_path.chmod(0o600)
  '';

  # Adds directories to a profile's skills.external_dirs, keeping whatever else
  # is there (entries added by hand, the rest of the skills section). Only for
  # profiles that already exist: it never creates a profile.
  hermesSkillDirsMerge = pkgs.writeScript "hermes-skill-dirs-merge" ''
    #!${pkgs.python3.withPackages (ps: [ ps.pyyaml ])}/bin/python3
    import sys
    import json
    import yaml
    from pathlib import Path

    config_path = Path(sys.argv[1])
    dirs = json.loads(sys.argv[2])

    # A missing profile is skipped, and so is a config that is a link (Nix
    # installed it whole; set the option in what generates it instead).
    if not config_path.exists() or config_path.is_symlink():
        sys.exit(0)
    with open(config_path, 'r') as f:
        config = yaml.safe_load(f) or {}

    skills = config.get('skills') or {}
    existing = skills.get('external_dirs') or []
    merged = existing + [d for d in dirs if d not in existing]
    if merged == existing:
        sys.exit(0)
    skills['external_dirs'] = merged
    config['skills'] = skills

    with open(config_path, 'w') as f:
        yaml.dump(config, f, default_flow_style=False, sort_keys=False)
    config_path.chmod(0o600)
  '';
in
{
  options.programs.hermes = {
    enable = lib.mkEnableOption "Hermes agent configuration management";

    # Data only: nothing in this module reads it. The host's Hermes setup
    # merges this file into config.yaml itself (pkgs/managed-config-merge), and
    # a system-level Hermes service built from this user's settings reads it
    # from here, since a file in a Home Manager config's `let` is out of its
    # reach.
    defaultConfigFile = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = ''
        JSON file of config.yaml defaults, merged three-way on every switch
        (keys changed in the dashboard or by hand are kept).
      '';
    };

    profiles = lib.mkOption {
      type = lib.types.attrsOf (
        lib.types.submodule {
          options = {
            plugins = {
              enabled = lib.mkOption {
                type = lib.types.listOf lib.types.str;
                default = [ ];
                description = "List of plugins to enable for this profile";
                example = [
                  "next-prompt"
                  "herald-push"
                ];
              };
            };
          };
        }
      );
      default = { };
      description = "Hermes profile configurations (declaratively manages plugins)";
      example = {
        default.plugins.enabled = [
          "next-prompt"
          "herald-push"
        ];
        worker.plugins.enabled = [
          "next-prompt"
          "herald-push"
          "extra-work-budget"
        ];
      };
    };

    extraSkillDirs = lib.mkOption {
      type = lib.types.attrsOf (lib.types.listOf lib.types.str);
      default = { };
      description = ''
        Per profile name ("default" is the main profile), skill directories
        to add to that profile's `skills.external_dirs`, so it can load
        skills kept outside its own skills directory. Merged on every switch;
        other entries are kept. Profiles that don't exist are skipped. Don't
        list profiles whose config.yaml Nix generates whole; set
        `skills.external_dirs` in that generated config instead.
      '';
      example = {
        default = [ "/home/alice/.hermes/team-skills" ];
        coder = [ "/home/alice/.hermes/team-skills" ];
      };
    };
  };

  config = lib.mkIf cfg.enable (
    let
      # Map each profile to its config file location
      configPathFor =
        name:
        if name == "default" then
          "${config.home.homeDirectory}/.hermes/config.yaml"
        else
          "${config.home.homeDirectory}/.hermes/profiles/${name}/config.yaml";
      profileConfigs = lib.mapAttrs (name: _: configPathFor name) cfg.profiles;

      skillDirCommands = lib.concatStringsSep "\n" (
        lib.mapAttrsToList (
          name: dirs:
          "run ${hermesSkillDirsMerge} ${lib.escapeShellArg (configPathFor name)} ${lib.escapeShellArg (builtins.toJSON dirs)}"
        ) cfg.extraSkillDirs
      );

      # Build activation commands to merge plugin config into existing configs
      activationCommands = lib.concatStringsSep "\n" (
        lib.mapAttrsToList (
          profileName: profileCfg:
          let
            configPath = profileConfigs.${profileName};
            pluginsJson = builtins.toJSON profileCfg.plugins.enabled;
          in
          "run ${hermesPluginMerge} ${lib.escapeShellArg configPath} ${lib.escapeShellArg pluginsJson}"
        ) cfg.profiles
      );
    in
    {
      home.activation.hermesPlugins = lib.hm.dag.entryAfter [ "writeBoundary" ] activationCommands;
      home.activation.hermesSkillDirs = lib.mkIf (cfg.extraSkillDirs != { }) (
        lib.hm.dag.entryAfter [ "hermesPlugins" ] skillDirCommands
      );
    }
  );
}
