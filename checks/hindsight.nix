{
  inputs,
  pkgs,
  system,
}:
let
  mkSystem =
    extra:
    inputs.nixpkgs-unstable.lib.nixosSystem {
      inherit system;
      modules = [
        ../modules/nixos/hindsight.nix
        { system.stateVersion = "26.05"; }
        extra
      ];
    };
  disabled = (mkSystem { }).config;
  enabled =
    (mkSystem {
      services.hindsight = {
        enable = true;
        host = "127.0.0.2";
        port = 18888;
        stateDir = "/var/lib/hindsight-test";
      };
    }).config;
  env = enabled.systemd.services.hindsight.environment;
in
assert !disabled.services.postgresql.enable;
assert !(builtins.hasAttr "hindsight" disabled.systemd.services);
assert enabled.services.postgresql.enable;
assert builtins.elem "hindsight" enabled.services.postgresql.ensureDatabases;
assert env.HINDSIGHT_API_HOST == enabled.services.hindsight.host;
assert env.HINDSIGHT_API_PORT == toString enabled.services.hindsight.port;
assert env.HOME == enabled.services.hindsight.stateDir;
assert env.HINDSIGHT_API_DATABASE_URL == "postgresql://hindsight@/hindsight?host=/run/postgresql";
assert builtins.elem "postgresql-setup.service"
  enabled.systemd.services.hindsight-postgresql-init.requires;
assert builtins.elem "postgresql-setup.service"
  enabled.systemd.services.hindsight-postgresql-init.after;
assert builtins.elem "hindsight-postgresql-init.service"
  enabled.systemd.services.hindsight.requires;
pkgs.runCommand "hindsight-module-check" { } "touch $out"
