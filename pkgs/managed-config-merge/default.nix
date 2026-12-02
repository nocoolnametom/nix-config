{
  lib,
  python3,
  writeShellApplication,
  writeText,
}:

# Three-way merge of Nix-declared defaults into a YAML/JSON config file that a
# web UI also edits: Nix changes land unless the UI changed that key since,
# and UI changes are kept and reported. See managed_config_merge.py.
let
  python = python3.withPackages (ps: [ ps.pyyaml ]);
in
writeShellApplication {
  name = "managed-config-merge";

  runtimeInputs = [ python ];

  text = ''
    exec ${python.interpreter} -I ${writeText "managed_config_merge.py" (builtins.readFile ./managed_config_merge.py)} "$@"
  '';

  meta = {
    description = "Merge declared defaults into a UI-edited config file, keeping the UI's changes";
    license = lib.licenses.mit;
    platforms = lib.platforms.unix;
    mainProgram = "managed-config-merge";
  };
}
