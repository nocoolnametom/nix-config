{
  lib,
  git,
  python3,
  writeShellApplication,
}:

# Takes the pull requests Hermes opened through review: see hermes_pr_watch.py.
# The module home/tdoggett/common/optional/services/hermes-git-publish.nix
# writes its config file and puts `hermes` on PATH.
writeShellApplication {
  name = "hermes-pr-watch";

  runtimeInputs = [ git ];

  text = ''
    exec ${python3.interpreter} -I ${./hermes_pr_watch.py} "$@"
  '';

  meta = {
    description = "Turn review comments, conflicts and merges of an agent's pull requests into board cards";
    license = lib.licenses.mit;
    platforms = lib.platforms.linux;
    mainProgram = "hermes-pr-watch";
  };
}
