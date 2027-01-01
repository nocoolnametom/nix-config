{
  inputs,
  pkgs,
  system,
  # Active system names from flake outputs, used to generate one pre-push hook per system.
  # Defaults to empty so checks/ can still be imported standalone without the flake context.
  # HM configs are excluded: their keys use dynamic nix-secrets references that can break
  # flake evaluation if those attrs are missing. NixOS keys are static; Darwin is safe too.
  nixosNames ? [ ],
  darwinNames ? [ ],
  ...
}:
let
  # Create one pre-push hook that evaluates a single config's drvPath.
  # On success: exits 0, pre-commit prints "Passed" for this hook's line.
  # On failure: prints filtered error output and exits 1 (or 0 for warn-only).
  # Filtering drops Determinate Nix "unknown setting" warnings that are pure noise.
  mkEvalHook =
    {
      hookKey, # Used as the Nix attribute key and the generated script's filename
      displayName, # Shown in pre-commit's progress line (e.g. "eval nixos/pangolin11")
      attr, # Flake installable to evaluate (must produce a derivation)
    }:
    {
      enable = true;
      name = displayName;
      description = "Evaluate ${displayName} before push";
      language = "system";
      entry = toString (
        pkgs.writeShellScript hookKey ''
          if result=$(nix eval '${attr}' --apply 'drv: drv.drvPath' 2>&1); then
            true
          else
            printf "%s\n" "$result" | grep -v "^warning: unknown setting" >&2
            exit 1
          fi
        ''
      );
      stages = [ "pre-push" ];
      pass_filenames = false;
      files = "\\.nix$";
    };

  # Sanitize a string for use as a Nix attribute key / shell script filename.
  sanitize = builtins.replaceStrings [ "@" "." " " "/" ] [ "-at-" "-" "-" "-" ];

  nixosHooks = builtins.listToAttrs (
    map (name: {
      name = "eval-nixos-${name}";
      value = mkEvalHook {
        hookKey = "eval-nixos-${name}";
        displayName = "eval nixos/${name}";
        attr = ".#nixosConfigurations.${name}.config.system.build.toplevel";
      };
    }) nixosNames
  );

  darwinHooks = builtins.listToAttrs (
    map (name: {
      name = "eval-darwin-${sanitize name}";
      value = mkEvalHook {
        hookKey = "eval-darwin-${sanitize name}";
        displayName = "eval darwin/${name}";
        attr = ".#darwinConfigurations.${name}.config.system.build.toplevel";
      };
    }) darwinNames
  );

in
{
  pre-commit-check = inputs.pre-commit-hooks.lib.${system}.run {
    # Point at the repository root, not the checks/ directory: git-hooks.nix
    # initializes src as a fresh git repository, so the hook's filename-free
    # scan (git ls-files) must see every tracked file, and the allow-list's
    # repo-relative path:regex entries must resolve against the root.
    # From checks/default.nix the repo root is one level up (../.).
    src = builtins.path {
      path = ../.;
      name = "pre-commit-check-source";
    };
    # pre-push is included so `jj git push` (which invokes git internally)
    # runs the same lint/format checks that git users get at commit time —
    # jj has no pre-commit equivalent, so push is the only mandatory enforcement point.
    default_stages = [
      "pre-commit"
      "pre-push"
    ];
    hooks = {
      # ========== General ==========
      check-added-large-files.enable = true;
      check-case-conflicts.enable = true;
      check-executables-have-shebangs.enable = true;
      check-shebang-scripts-are-executable.enable = true;
      check-merge-conflicts.enable = true;
      detect-private-keys.enable = true;
      fix-byte-order-marker.enable = true;
      mixed-line-endings.enable = true;
      trim-trailing-whitespace = {
        enable = true;
        # Unified diffs mark blank context lines with a single space; trimming
        # it rewrites the patch (e.g. pkgs/mormonquotes/fix-php84.patch).
        excludes = [ "\\.patch$" ];
      };

      forbid-submodules = {
        enable = true;
        name = "forbid submodules";
        description = "forbids any submodules in the repository";
        language = "fail";
        entry = "submodules are not allowed in this repository:";
        types = [ "directory" ];
      };

      # This repo is PUBLIC. Catch RFC 1918 host IPs (and any literal from
      # the local, out-of-repo forbidden-strings file) before they land in
      # source. Exceptions go in checks/no-identifying-values.allow (one
      # path:regex per line, reason above). The forbidden-strings file is
      # ${XDG_CONFIG_HOME:-$HOME/.config}/nix-config/forbidden-strings and is
      # skipped with a note when absent. Matched literals are never printed.
      #
      # The allow-list is a separate file the script reads at runtime.
      # builtins.path creates a proper Nix store path that git-hooks.nix
      # can copy to the build machine; the store path is then in
      # NO_IDENTIFYING_VALUES_ALLOW (set by the wrapper below) so the
      # script finds it regardless of where it was copied to.
      no-identifying-values = {
        enable = true;
        name = "no identifying values";
        description = "forbids RFC 1918 IPs and locally-listed identifying literals in this public repo";
        language = "system";
        entry = "${pkgs.writeShellScriptBin "no-identifying-values" ''
          # Put GNU grep on PATH: outside `nix develop` on macOS the
          # caller's PATH may resolve `grep` to BSD grep, which lacks -P;
          # the hook suppresses that error and would silently pass.
          export PATH="${pkgs.gnugrep}/bin:$PATH"
          export NO_IDENTIFYING_VALUES_ALLOW=${
            builtins.path {
              path = ./no-identifying-values.allow;
              name = "no-identifying-values.allow";
            }
          }
          # Invoke the hook with the Nix-store Bash interpreter. The hook
          # carries a `#!/usr/bin/env bash` shebang, but Nix build
          # sandboxes have no /usr/bin/env, so `exec`-ing the file directly
          # would fail there even though it works on a normal shell.
          exec ${pkgs.bash}/bin/bash ${./no-identifying-values} "$@"
        ''}/bin/no-identifying-values";
        types = [ "text" ];
        pass_filenames = false;
      };

      # Agents' tool output masks secret-looking text as `***`, and an agent
      # editing a file can write the mask back: PR #25 merged
      # `Authorization: Bearer ***` in place of `$token`, and every GitHub
      # API call from git_publish failed with 401. Code never needs `***`.
      no-redaction-marks = {
        enable = true;
        name = "no redaction marks";
        description = "forbids `***` (a masked secret written back by an agent) in code";
        language = "system";
        entry = "${pkgs.writeShellScript "no-redaction-marks" ''
          if ${pkgs.gnugrep}/bin/grep -nF '***' -- "$@"; then
            echo "Found '***' above: probably a masked value an agent wrote back. Restore the original text." >&2
            exit 1
          fi
        ''}";
        files = "\\.(nix|sh|bash|py|ya?ml|json|toml)$";
        excludes = [ "^checks/default\\.nix$" ]; # this hook's own pattern
      };

      # Neither check-fast nor check-eval reads Python, so a file that doesn't
      # even parse passed both: on 2026-12-19 a Hermes card committed a
      # plugin with literal `\n` text in its code and reported "all checks
      # pass". This parses each changed .py file (nothing is run or written).
      python-parses = {
        enable = true;
        name = "python parses";
        description = "fails on a Python file with a syntax error";
        language = "system";
        entry = "${pkgs.writeShellScript "python-parses" ''
          exec ${pkgs.python3}/bin/python3 -I -c '
          import ast, sys
          bad = 0
          for path in sys.argv[1:]:
              try:
                  with open(path, "rb") as f:
                      ast.parse(f.read(), filename=path)
              except SyntaxError as e:
                  bad = 1
                  print(f"{path}:{e.lineno}: {e.msg}", file=sys.stderr)
          sys.exit(bad)
          ' "$@"
        ''}";
        types = [ "python" ];
      };

      destroyed-symlinks = {
        enable = true;
        name = "destroyed-symlinks";
        description = "detects symlinks which are changed to regular files with a content of a path which that symlink was pointing to.";
        # Use `packages`, not `checks`: git-hooks.nix builds `checks` by filtering every
        # bundled tool with a warning on failure, so touching it prints
        # "Skipping phpstan/purs-tidy because it failed to evaluate" on each eval.
        # `packages` uses the same filter silently and yields the identical derivation.
        package = inputs.pre-commit-hooks.packages.${system}.pre-commit-hooks;
        entry = "${inputs.pre-commit-hooks.packages.${system}.pre-commit-hooks}/bin/destroyed-symlinks";
        types = [ "symlink" ];
      };

      # ========== nix ==========
      nixfmt.enable = true;

      # ========== shellscripts ==========
      shfmt.enable = true;

      end-of-file-fixer.enable = true;

      # ========== pre-push: per-system nix evaluation ==========
      # Individual hooks for each active system are merged in below.
      # Each produces its own "Passed/Failed" line in the pre-commit output.
      # Archived and HM-only systems are intentionally excluded.
      # Archived: not actively maintained.
      # HM-only (vm1, steammachine, steamdeck): config keys use dynamic nix-secrets refs that can
      # cause flake evaluation failures if those attrs are missing from nix-secrets.
    }
    // nixosHooks
    // darwinHooks;
  };
}
// {
  # The main SOUL keeps the board-discipline rules (chat sessions don't poll,
  # reclaim or reprioritize; heartbeating cards are judged by model progress).
  # A prompt-only rule: this anchor check is its test; behaviour is judged live.
  board-discipline = import ./board-discipline.nix {
    inherit pkgs;
    inherit (pkgs) lib;
  };

  # Text check for the PebbleOS category instructions: the pebble-scout skill
  # and the lab profile must state the three categories and that the phone
  # app list is a UI/container list, not a fourth kind. Pure grep; fails on
  # the pre-fix text, passes on the corrected text. No agent simulated.
  pebble-scout-categories = import ./pebble-scout-categories.nix {
    inherit pkgs;
  };
}
// pkgs.lib.optionalAttrs pkgs.stdenv.hostPlatform.isLinux {
  hindsight-module = import ./hindsight.nix {
    inherit inputs pkgs system;
  };
}
// pkgs.lib.optionalAttrs (system == "x86_64-linux") {
  hermes-hindsight = import ./hermes-hindsight.nix {
    inherit inputs pkgs;
  };
  review-coverage-check = import ./review-coverage.nix {
    inherit inputs pkgs;
  };
}
