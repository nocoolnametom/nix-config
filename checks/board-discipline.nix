# Asserts the standing board-discipline rules are present in the main SOUL.
#
# Run: nix build .#checks.x86_64-linux.board-discipline
# (or let `nix flake`/check-eval build it).
{ lib, pkgs, ... }:
let
  soul = ../home/tdoggett/common/optional/hermes/profiles/main.SOUL.md;
  # Anchors are matched on whitespace-collapsed text (newlines -> spaces).
  anchors = [
    # Chat sessions never poll the board in sleep loops and never
    # reclaim/dispatch/reprioritize on their own.
    "Chat sessions do not poll the board in sleep loops"
    "do not reclaim, dispatch or reprioritize cards on their own"
    "board-advance and the stall watch own the board"
    # A stuck card: say so to Tom or comment on the card and leave it.
    "says so to Tom or comments on the card and leaves it"
    # Fresh heartbeats are never reclaimed for "no file writes"; the
    # test is model progress.
    "A card with fresh heartbeats is never reclaimed"
    "the test is model progress"
  ];
in
pkgs.runCommand "board-discipline-check" { } ''
    set -euo pipefail
    collapsed=$(tr '\n' ' ' < ${soul} | sed -E 's/[[:space:]]+/ /g')
  ${lib.concatStringsSep "\n" (
    map (a: ''
      grep -qF -- ${lib.escapeShellArg a} <<<"$collapsed" || {
        echo "board discipline rule missing from main.SOUL.md: ${a}" >&2
        exit 1
      }
    '') anchors
  )}
    touch $out
''
