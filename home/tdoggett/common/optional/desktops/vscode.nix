# VS Code's settings.json is managed the same way Hermes manages config.yaml
# (home/tdoggett/common/optional/hermes/default.nix): Nix declares the defaults
# and a home.activation merges them three-way into the live file with
# pkgs/managed-config-merge on every switch, so the editor stays writable.
#
#  * vscodeSettingsDefaults is the JSON baseline Nix declares. On each switch
#    managed-config-merge applies it to the live settings.json: a key the editor
#    has not changed follows Nix, including a *changed* Nix value; a key it has
#    changed is kept and reported as an override; a key Nix retires is removed
#    unless the editor changed it. What Nix last wrote lives in the
#    .settings.json.nix-state.json sidecar next to the file, so the state (not
#    the file text) carries the editor's edits.
#
#  * programs.vscode's userSettings is deliberately NOT used: it renders
#    settings.json as a read-only store symlink, which is what makes saving from
#    inside the editor fail. enableUpdateCheck is left unset for the same
#    reason - any non-empty declared-settings set makes home-manager write a
#    settings.json of its own (it injects update.mode when updates are off).
#    "update.mode" = "none" lives in the baseline instead.
#
# managed-config-merge reads JSONC (comments, trailing commas) but rewrites
# strict JSON, so comments the editor adds are lost on a rewrite; that is fine
# because the state file, not the file text, carries the editor's edits.
{
  pkgs,
  lib,
  config,
  ...
}:
let
  vscodeSettingsDefaults = (pkgs.formats.json { }).generate "vscode-settings-defaults.json" {
    "diffEditor.ignoreTrimWhitespace" = false;
    "editor.fontLigatures" = true;
    "editor.inlineSuggest.enabled" = true;
    "editor.minimap.autohide" = "scroll";
    "editor.minimap.enabled" = true;
    "editor.minimap.renderCharacters" = false;
    "editor.minimap.scale" = 1;
    "editor.renderWhitespace" = "trailing";
    "editor.stickyScroll.enabled" = true;
    "editor.suggest.preview" = true;
    "files.autoSave" = "onWindowChange";
    "files.autoSaveWhenNoErrors" = true;
    "git.autofetch" = true;
    "javascript.inlayHints.enumMemberValues.enabled" = true;
    "javascript.inlayHints.functionLikeReturnTypes.enabled" = true;
    "javascript.inlayHints.parameterNames.enabled" = "all";
    "javascript.inlayHints.parameterTypes.enabled" = true;
    "javascript.inlayHints.propertyDeclarationTypes.enabled" = true;
    "javascript.inlayHints.variableTypes.enabled" = true;
    "redhat.telemetry.enabled" = false;
    "telemetry.telemetryLevel" = "error";
    "typescript.inlayHints.enumMemberValues.enabled" = true;
    "typescript.inlayHints.functionLikeReturnTypes.enabled" = true;
    "typescript.inlayHints.parameterNames.enabled" = "all";
    "typescript.inlayHints.parameterTypes.enabled" = true;
    "typescript.inlayHints.propertyDeclarationTypes.enabled" = true;
    "typescript.inlayHints.variableTypes.enabled" = true;
    "update.mode" = "none";
    "window.titleBarStyle" = "custom";
    "workbench.activityBar.location" = "top";
    "workbench.editor.pinnedTabsOnSeparateRow" = true;
    "workbench.editor.wrapTabs" = true;
    "chat.tools.terminal.autoApprove" = {
      "sudo nix-store" = true;
      "nix-store" = true;
      "true" = true;
      "cp" = true;
      "mv" = true;
      "wc" = true;
      "ls" = true;
      "cat" = true;
      "echo" = true;
      "pwd" = true;
      "cd" = true;
      "touch" = true;
      "mkdir" = true;
      "rm" = true;
      "rmdir" = true;
      "sort" = true;
      "tail" = true;
      "head" = true;
      "find" = true;
      "grep" = true;
      "date" = true;
      "whoami" = true;
      "df" = true;
      "du" = true;
      "uptime" = true;
      "nix" = true;
      "nix-prefetch-url" = true;
      "sed" = true;
    };
    "chat.agent.maxRequests" = 300;
    "chat.allowAnonymousAccess" = true;
    "chat.customAgentInSubagent.enabled" = true;
    "chat.editing.confirmEditRequestRemoval" = false;
    "mcp.servers.my-mcp-server.type" = "playwright";
    "mcp.servers.my-mcp-server.command" = "${pkgs.nodejs}/bin/npx";
    "mcp.servers.my-mcp-server.args" = [ "@playwright/mcp@latest" ];
  };

  # One command to see which settings the editor changed away from the Nix
  # baseline: it runs managed-config-merge in --check mode against the same
  # baseline the activation uses, so the store path never has to be dug out.
  # Prints `override <key>: keeping <value> (Nix default <value>)` per key, so
  # the good ones can be folded back into vscodeSettingsDefaults.
  vscodeSettingsDiff = pkgs.writeShellScriptBin "vscode-settings-diff" ''
    exec ${lib.getExe pkgs.managed-config-merge} --defaults ${vscodeSettingsDefaults} --format json --check ${lib.escapeShellArg "${config.xdg.configHome}/Code/User/settings.json"}
  '';
in
{
  programs.vscode = {
    enable = lib.mkDefault true;
    # 2026-11-06: take the package from nixos-unstable, not the default (stable) set.
    # nixos-26.05 backported VS Code 1.144.0 (nixpkgs PR #580502) without the matching
    # generic.nix change, so its patchPhase still deletes
    # resources/app/node_modules/@vscode/ripgrep/bin/rg, which moved to
    # @vscode/ripgrep-universal/bin/<platform>/rg in 1.122.0. The stable build therefore
    # fails with "rm: cannot remove ...ripgrep/bin/rg: No such file or directory".
    # The unstable recipe handles both layouts. VS Code is unfree, so Hydra never puts it
    # in cache.nixos.org; every host downloads and patches it locally whichever set we use,
    # so this costs nothing extra. Revisit once stable's generic.nix catches up.
    package = lib.mkDefault pkgs.unstable.vscode;
    mutableExtensionsDir = lib.mkDefault true;
    profiles.default = {
      extensions = with pkgs.vscode-extensions; [
        vscodevim.vim
        ms-vscode-remote.remote-ssh
        redhat.vscode-yaml
        jnoortheen.nix-ide
        christian-kohler.path-intellisense
        codezombiech.gitignore
        signageos.signageos-vscode-sops
        eamodio.gitlens
      ];
    };
  };

  # `vscode-settings-diff` (home.packages) lists the keys the editor changed
  # away from the baseline, for folding back into vscodeSettingsDefaults.
  home.packages = [ vscodeSettingsDiff ];

  # Merge the Nix-declared baseline into the live settings.json on every switch,
  # the way hermesAgentManagedDefaults does for ~/.hermes/config.yaml. Prints
  # each key the editor overrides and retires nothing it changed.
  home.activation.vscodeSettingsManaged = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
    run ${lib.getExe pkgs.managed-config-merge} --defaults ${vscodeSettingsDefaults} --format json ${lib.escapeShellArg "${config.xdg.configHome}/Code/User/settings.json"}
  '';

  # Persistence: .vscode, .config/Code (declare in system-level persistence files)
}
