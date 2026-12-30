{
  lib,
  python3,
  git,
  writeShellApplication,
  writeText,
}:

# `brain`: keeps a plain-markdown work notebook current without a language
# model: mirrors Jira issues dropped into its inbox as JSON, reports where
# they disagree with local git branches, indexes the notes, and prints
# size-capped context packs for agents. See second_brain.py.
writeShellApplication {
  name = "brain";

  runtimeInputs = [
    python3
    git
  ];

  text = ''
    exec ${python3.interpreter} -I ${writeText "second_brain.py" (builtins.readFile ./second_brain.py)} "$@"
  '';

  meta = {
    description = "Script-maintained markdown work notebook: Jira mirror, drift report, index and context packs";
    license = lib.licenses.mit;
    platforms = lib.platforms.unix;
    mainProgram = "brain";
  };
}
