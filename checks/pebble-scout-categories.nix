# Text/dry-run check for the pebble-scout category instructions: runs
# checks/pebble-scout-categories.sh against a copy of this repo. It fails on
# the pre-fix text (the skill files or the clarification are missing) and
# passes on the corrected text. Pure text: no agent is simulated.
{ pkgs, ... }:
let
  # Same whole-repo copy the pre-commit hook source uses (checks/default.nix).
  src = builtins.path {
    path = ../.;
    name = "pebble-scout-categories-src";
  };
in
pkgs.runCommand "pebble-scout-categories"
  {
    nativeBuildInputs = [ pkgs.gnugrep ];
  }
  ''
    ${pkgs.bash}/bin/bash ${./pebble-scout-categories.sh} ${src}
    touch $out
  ''
