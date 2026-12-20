{
  inputs,
  pkgs,
  ...
}:
# Builds the review-coverage checker together with its offline tests and
# fails the build if any test fails. The check itself is not a pre-commit
# hook (it operates on board cards, not repo files); it is invoked by the
# board's review checks and by a human verifying a review.
let
  checker = pkgs.writeShellApplication {
    name = "review-coverage-check";
    runtimeInputs = [
      pkgs.bash
      pkgs.gnugrep
      pkgs.gnused
      pkgs.coreutils
      pkgs.findutils # normalize() pipes through xargs
    ];
    text = builtins.readFile ./review-coverage/review-coverage-check.sh;
  };
in
pkgs.runCommand "review-coverage-check"
  {
    nativeBuildInputs = [
      checker
      pkgs.bash
      pkgs.gnugrep
      pkgs.gnused
      pkgs.coreutils
    ];
  }
  ''
    bash ${./review-coverage/test.sh}
    touch $out
  ''
