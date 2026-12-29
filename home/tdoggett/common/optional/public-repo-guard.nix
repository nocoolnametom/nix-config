# The private word list for this public repo's no-identifying-values commit hook
# (checks/no-identifying-values): one string per line, from nix-secrets'
# publicRepo.forbiddenStrings. Import it on machines this repo is committed from.
# Without the list the hook still runs, but skips this part with a note.
{ configVars, lib, ... }:
let
  strings = configVars.publicRepo.forbiddenStrings or [ ];
in
{
  xdg.configFile."nix-config/forbidden-strings" = lib.mkIf (strings != [ ]) {
    text = lib.concatLines strings;
  };
}
