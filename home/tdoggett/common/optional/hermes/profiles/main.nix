# The "main" Hermes profile (its SOUL is main.SOUL.md beside this file).
# Shared values come from ../default.nix as the `hermes` module argument.
{
  config,
  hermes,
  ...
}:
let
  inherit (hermes)
    hermesProjectsRoot
    ;
in
{
  services.hermes-agent = {
    # The main profile: Tom's homelab assistant and the foreman between him
    # and the build team. The first paragraph is upstream's default SOUL.
    hermesHomeFiles."SOUL.md" =
      builtins.replaceStrings
        [ "@hermesProjectsRoot@" "@scopeRule@" ]
        [ hermesProjectsRoot config.services.hermes-build-team.scopeRule ]
        (builtins.readFile ./main.SOUL.md);
  };
}
