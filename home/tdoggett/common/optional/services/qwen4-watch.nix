# Daily check for when Qwen 4 can run here. A Hermes cron job runs it as a
# script with no agent: empty output is a silent run, any output is delivered
# (and is also emailed with `notify-email`, notify-email.nix). Each notice is
# sent once (marker files in ~/.local/state/qwen4-watch).
#
# Qwen 4 support landed in llama.cpp build 12969 (PR #33626, release v1.1.1 =
# b12977, 2026-12-04). Two things have to catch up, and each gets a notice:
#   1. a nixpkgs branch this flake follows ships llama-cpp with it, so a
#      `nix flake update` brings it to the system llama.cpp; and
#   2. the llama-server Lemonade launches (its own HIP build, separate from
#      the system one) has it. Only then can Lemonade load a Qwen 4 GGUF.
# barliman and bill deploy the same flake, so barliman stands in for both.
#
# Set up on barliman with:
#   hermes cron create --name "Qwen 4 watch" --schedule "every 1440m" \
#     --script qwen4-watch.sh --no-agent --deliver ntfy
# Remove this module and the job once both notices have arrived.
{ pkgs, ... }:
let
  watch = pkgs.writeShellApplication {
    name = "qwen4-watch";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.curl
      pkgs.gnugrep
      pkgs.gnused
      pkgs.systemd
    ];
    text = ''
      min_build=12969 # first llama.cpp build with Qwen 4
      min_semver=1.1.1
      state=''${XDG_STATE_HOME:-$HOME/.local/state}/qwen4-watch
      mkdir -p "$state"

      # A llama.cpp version is either a build number (12653, or "b12653") or,
      # since v1.0.0, semver.
      supports() {
        local v=''${1#b}
        if [[ $v =~ ^[0-9]+$ ]]; then
          [ "$v" -ge "$min_build" ]
        elif [[ $v =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
          [ "$(printf '%s\n%s\n' "$min_semver" "$v" | sort -V | head -1)" = "$min_semver" ]
        else
          return 1
        fi
      }

      announce() { # <marker> <subject> <body>
        [ -e "$state/$1" ] && return 0
        printf '%s\n\n%s\n\n' "$2" "$3"
        if ! printf '%s\n' "$3" | /etc/profiles/per-user/"$USER"/bin/notify-email "$2" hermes >/dev/null; then
          echo "(the email copy of this notice failed)"
        fi
        touch "$state/$1"
      }

      for branch in nixos-26.11 nixos-unstable; do
        url=https://raw.githubusercontent.com/NixOS/nixpkgs/$branch/pkgs/by-name/ll/llama-cpp/package.nix
        if ! version=$(curl -fsS --max-time 30 "$url" | sed -n 's/^ *version = "\(.*\)";.*/\1/p' | head -1); then
          echo "qwen4-watch: could not read llama-cpp's version on $branch" >&2
          exit 1
        fi
        if supports "$version"; then
          announce "nixpkgs-$branch" "Qwen 4: llama.cpp $version is in $branch" \
            "nixpkgs $branch now ships llama-cpp $version, which supports Qwen 4. A flake update brings it to the system llama.cpp on barliman and bill. Lemonade runs its own llama.cpp build, which may follow later; a second notice comes when Lemonade can load Qwen 4."
        fi
      done

      # The llama.cpp Lemonade launches: the build behind LEMONADE_GGML_HIP_PATH.
      hip=$(systemctl show lemond -p Environment --value | tr ' ' '\n' | sed -n 's/^LEMONADE_GGML_HIP_PATH=//p')
      server=''${hip%/lib/*}/bin/llama-server
      if [ -z "$hip" ] || [ ! -x "$server" ]; then
        echo "qwen4-watch: can't find the llama-server Lemonade uses (LEMONADE_GGML_HIP_PATH=$hip)" >&2
        exit 1
      fi
      line=$("$server" --version 2>&1 | grep -m1 '^version:' || true)
      build=$(sed -n 's/.*(build \([0-9]*\).*/\1/p' <<<"$line")
      if supports "''${build:-0}"; then
        announce lemonade "Qwen 4 is ready on barliman" \
          "Lemonade's llama.cpp is now $line, which supports Qwen 4 (build $min_build+). Download a GGUF (e.g. Qwen4-35B-A3B, Q4_K_M about 37 GB) and add it to Lemonade's catalog. bill runs the same flake, so it is ready once it has deployed the same commit."
      fi
    '';
  };
in
{
  services.hermes-agent.hermesHomeFiles."scripts/qwen4-watch.sh" = ''
    #!/bin/sh
    exec ${watch}/bin/qwen4-watch "$@"
  '';
}
