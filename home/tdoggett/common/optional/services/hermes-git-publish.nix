###############################################################################
#
#  hermes-git-publish - let sandboxed Hermes agents publish branches and PRs
#
#  The build team's shells run as agent-worker, which has no network and no
#  credentials (hosts/common/optional/services/agent-worker.nix), so an agent
#  can commit but never push. This adds a `git_publish` tool (plugin in
#  home/tdoggett/hermes-plugins/git-publish) to the profiles listed in
#  `profiles`. The tool runs in the Hermes process, as this user, and calls
#  `hermes-git-publish`, which:
#
#    - accepts only a clone under the worker's home (or, in system mode,
#      hermes-system's projects.root, shared with the worker) whose `origin` is one of
#      `repos`, and only a branch starting with `branchPrefix` or a card
#      branch Hermes named (`projectBranchPrefixes`) (so never the
#      default branch);
#    - pulls the branch's commits out of the sandbox as a git bundle over the
#      worker SSH login (the sandbox gets nothing back);
#    - pushes them without --force (a branch that diverged on GitHub is
#      refused) using a one-hour token of the GitHub App
#      (configVars.github.app, key in sops), never the user's own keys;
#    - opens a pull request, or reports the open one for that branch.
#
#  With --test-host (the `git_test_deploy` tool) it instead pushes the branch
#  to `testing-<host>` for comin to apply with `nixos-rebuild test`: only for
#  `testDeploy.repo` and `testDeploy.hosts`, only a branch on top of GitHub's
#  current main, never over another test still on that branch (pushed
#  with a lease, so a branch that moved meanwhile is refused too), and never
#  a branch that changes one of `testDeploy.frozenOptions` on that host.
#  Note the service user itself can mint App tokens, so for the unsandboxed
#  main profile these rules are its SOUL's, not this tool's.
#
#  A GitHub ruleset on the default branch that the App can't bypass is the
#  second layer; this module is the first.
#
#  Profiles whose config.yaml Nix generates must also list "git-publish" in
#  their plugins.enabled: hermes-build-team.nix does that for its roles when
#  they are in `profiles`; others (e.g. the worker profile) add it themselves.
#
###############################################################################
{
  config,
  configVars,
  lib,
  osConfig,
  pkgs,
  ...
}:
let
  cfg = config.services.hermes-git-publish;
  systemMode = osConfig.services.hermes-system.enable or false;
  worker =
    osConfig.services.agent-worker or {
      user = "agent-worker";
      home = "/var/lib/agent-worker";
    };
  # Where a card's clone may be: the worker's home, plus in system mode the
  # clones the service shares with agent-worker (hermes-system projects.root).
  repoRoots = [
    worker.home
  ]
  ++ lib.optional systemMode osConfig.services.hermes-system.projects.root;

  publish = pkgs.writeShellApplication {
    name = "hermes-git-publish";
    # The worker-side commands are built here on purpose (validated names only).
    excludeShellChecks = [ "SC2029" ];
    runtimeInputs = [
      pkgs.coreutils
      pkgs.curl
      pkgs.git
      pkgs.gnused
      pkgs.jq
      osConfig.nix.package
      pkgs.openssh
    ];
    text = ''
      usage() {
        echo "usage: hermes-git-publish --repo-path PATH --branch NAME --title TITLE [--base BRANCH] [--draft] [--origin TEXT] < body" >&2
        echo "       hermes-git-publish --repo-path PATH --branch NAME --test-host HOST" >&2
        exit 2
      }
      fail() {
        echo "git_publish refused: $*" >&2
        exit 1
      }

      prefix=${lib.escapeShellArg cfg.branchPrefix}
      project_prefixes=(${lib.escapeShellArgs cfg.projectBranchPrefixes})
      roots=(${lib.escapeShellArgs repoRoots})
      allowed=${lib.escapeShellArg (lib.concatStringsSep "\n" cfg.repos)}

      test_hosts=(${lib.escapeShellArgs cfg.testDeploy.hosts})
      test_repo=${lib.escapeShellArg cfg.testDeploy.repo}
      frozen_options=(${lib.escapeShellArgs cfg.testDeploy.frozenOptions})

      repo_path="" branch="" title="" base=main draft=false origin="" test_host=""
      while [ $# -gt 0 ]; do
        case $1 in
          --repo-path) repo_path=''${2:-}; shift 2 ;;
          --branch) branch=''${2:-}; shift 2 ;;
          --title) title=''${2:-}; shift 2 ;;
          --base) base=''${2:-}; shift 2 ;;
          --origin) origin=''${2:-}; shift 2 ;;
          --draft) draft=true; shift ;;
          --test-host) test_host=''${2:-}; shift 2 ;;
          *) usage ;;
        esac
      done
      [ -n "$repo_path" ] && [ -n "$branch" ] || usage
      [ -n "$test_host" ] || [ -n "$title" ] || usage
      body=$(cat)

      # Test mode: push the branch to testing-<host> instead of opening a pull
      # request; comin on that host applies it with `nixos-rebuild test`.
      if [ -n "$test_host" ]; then
        host_ok=false
        for h in "''${test_hosts[@]}"; do [ "$h" = "$test_host" ] && host_ok=true; done
        $host_ok || fail "'$test_host' is not a test host (allowed: ''${test_hosts[*]:-none})"
        [ "$base" = main ] || fail "a test deploy builds on main (comin applies only a testing branch on top of main)"
      fi

      # Names go into a command line on the worker side, so only plain ones.
      safe='^[A-Za-z0-9._/@+-]+$'
      [[ $repo_path =~ $safe && $repo_path != *..* ]] || fail "repo_path '$repo_path' has unsupported characters"
      in_root=false
      for root in "''${roots[@]}"; do
        [[ $repo_path == "$root"/* ]] && in_root=true
      done
      $in_root || fail "repo_path must be a clone under ''${roots[*]}"
      [[ $branch =~ $safe && $base =~ $safe ]] || fail "branch names may use only letters, digits and . _ / @ + -"
      branch_ok=false
      [[ $branch == "$prefix"?* ]] && branch_ok=true
      for p in "''${project_prefixes[@]}"; do
        [[ $branch =~ ^"$p"t_[0-9a-f]+(-|$) ]] && branch_ok=true
      done
      $branch_ok || fail "branch '$branch' must start with '$prefix'${
        lib.optionalString (cfg.projectBranchPrefixes != [ ]) " or be a card branch (<project>/t_<id>...)"
      }"
      [ "$branch" != "$base" ] || fail "branch and base are the same"
      git check-ref-format --branch "$branch" >/dev/null 2>&1 || fail "'$branch' is not a valid branch name"
      git check-ref-format --branch "$base" >/dev/null 2>&1 || fail "'$base' is not a valid branch name"

      state=''${XDG_STATE_HOME:-$HOME/.local/state}/hermes-git-publish
      mkdir -p "$state/repos"
      in_worker() {
        ssh -F /dev/null -o BatchMode=yes -o ConnectTimeout=10 -o IdentitiesOnly=yes \
          -o IdentityAgent=none -o StrictHostKeyChecking=accept-new \
          -o UserKnownHostsFile="$state/known_hosts" -i ${lib.escapeShellArg cfg.sshKey} \
          ${lib.escapeShellArg "${worker.user}@127.0.0.1"} "$@"
      }

      url=$(in_worker "git -C '$repo_path' remote get-url origin") || fail "$repo_path is not a git clone with an 'origin' remote"
      slug=$(sed -E -e 's#^(https://github\.com/|git@github\.com:|ssh://git@github\.com/)##' -e 's#/$##' -e 's#\.git$##' <<<"$url")
      grep -qxF -- "$slug" <<<"$allowed" || fail "origin '$url' is not an allowed repository (allowed: $(tr '\n' ' ' <<<"$allowed"))"
      [ -z "$test_host" ] || [ "$slug" = "$test_repo" ] || fail "test deploys are only for $test_repo"
      in_worker "git -C '$repo_path' rev-parse --verify --quiet 'refs/heads/$branch'" >/dev/null \
        || fail "no local branch '$branch' in $repo_path; commit your work on it first"
      in_worker "git -C '$repo_path' rev-parse --verify --quiet 'refs/remotes/origin/$base'" >/dev/null \
        || fail "the clone has no origin/$base to compare against"
      dirty=$(in_worker "git -C '$repo_path' status --porcelain --untracked-files=no" || true)

      token=$(${lib.getExe pkgs.github-app-token} --app-id ${lib.escapeShellArg (toString cfg.appId)} \
        --installation-id ${lib.escapeShellArg (toString cfg.installationId)} \
        --key-file ${lib.escapeShellArg cfg.keyFile}) || fail "could not get a GitHub App token"
      # The token reaches git through the environment, not the command line.
      export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.https://github.com/.extraheader
      GIT_CONFIG_VALUE_0="AUTHORIZATION: basic $(printf 'x-access-token:%s' "$token" | base64 -w0)"
      export GIT_CONFIG_VALUE_0 GIT_TERMINAL_PROMPT=0
      remote=https://github.com/$slug

      mirror=$state/repos/''${slug//\//__}.git
      [ -d "$mirror" ] || git init -q --bare "$mirror"
      git -C "$mirror" fetch -q "$remote" "+refs/heads/$base:refs/remotes/origin/$base" \
        || fail "could not fetch $base from $slug"

      bundle=$(mktemp)
      trap 'rm -f "$bundle"' EXIT
      in_worker "git -C '$repo_path' bundle create - 'refs/heads/$branch' --not 'refs/remotes/origin/$base'" >"$bundle" 2>/dev/null \
        || fail "'$branch' has no commits beyond the clone's origin/$base"
      git -C "$mirror" bundle verify -q "$bundle" >/dev/null 2>&1 \
        || fail "'$branch' builds on commits that are not on GitHub's $base"
      git -C "$mirror" fetch -q "$bundle" "+refs/heads/$branch:refs/publish/$branch"
      ahead=$(git -C "$mirror" rev-list --count "refs/remotes/origin/$base..refs/publish/$branch")
      [ "$ahead" -gt 0 ] || fail "'$branch' has nothing that isn't already on $base"

      if [ -n "$test_host" ]; then
        testing=testing-$test_host
        git -C "$mirror" merge-base --is-ancestor refs/remotes/origin/main "refs/publish/$branch" \
          || fail "'$branch' is not on top of GitHub's current main; rebase it onto origin/main first (comin ignores a testing branch that isn't)"
        # Frozen options: settings a temporary deploy must not change, because
        # undoing it (reboot, daily reset) would destroy state, e.g. kanidm
        # deletes provisioned clients that leave its config. Evaluated on both
        # commits; source paths are normalised (they change with every commit).
        frozen_eval() {
          nix eval --json "git+file://$mirror?rev=$1#nixosConfigurations.$test_host.config.$2" \
            | sed -E 's#/nix/store/[0-9a-z]{32}-source/#<source>/#g' | jq -S -c .
        }
        main_rev=$(git -C "$mirror" rev-parse refs/remotes/origin/main)
        branch_rev=$(git -C "$mirror" rev-parse "refs/publish/$branch")
        for opt in "''${frozen_options[@]}"; do
          before=$(frozen_eval "$main_rev" "$opt" 2>"$state/eval.err") \
            || fail "could not evaluate $opt for $test_host on main: $(tail -3 "$state/eval.err")"
          after=$(frozen_eval "$branch_rev" "$opt" 2>"$state/eval.err") \
            || fail "could not evaluate $opt for $test_host on '$branch' (does the branch evaluate?): $(tail -3 "$state/eval.err")"
          [ "$before" = "$after" ] \
            || fail "'$branch' changes $opt on $test_host, which a test deploy may not (undoing it destroys state). Test a commit without that part: make a branch at the last commit before it (e.g. '$prefix<card id>-test') and test that; the full branch goes to the pull request and is checked after the merge"
        done

        # Who holds the testing branch now: nobody (missing, or main or behind
        # it, as the daily reset leaves it), this same branch (an earlier push
        # of it, or the exact commit this tool last pushed for it, so a
        # rebased card can test again), or another test, never overwritten.
        mkdir -p "$state/testing"
        holder="$state/testing/$test_host"
        current=""
        if git -C "$mirror" fetch -q "$remote" "+refs/heads/$testing:refs/remotes/origin/$testing" 2>/dev/null; then
          current=$(git -C "$mirror" rev-parse "refs/remotes/origin/$testing")
          git -C "$mirror" merge-base --is-ancestor "$current" refs/remotes/origin/main \
            || git -C "$mirror" merge-base --is-ancestor "$current" "refs/publish/$branch" \
            || [ "$(cat "$holder" 2>/dev/null)" = "$current $branch" ] \
            || fail "$testing is in use by another test (it has commits that are on neither main nor '$branch'); wait until it is merged or reset, or ask the human"
        fi
        # The lease: refused if the branch moved since it was read just now.
        if ! out=$(git -C "$mirror" push --porcelain --force-with-lease="refs/heads/$testing:$current" \
          "$remote" "refs/publish/$branch:refs/heads/$testing" 2>&1); then
          fail "push to $testing was rejected: $(tail -3 <<<"$out")"
        fi
        echo "$(git -C "$mirror" rev-parse "refs/publish/$branch") $branch" >"$holder"
        sha=$(git -C "$mirror" rev-parse --short "refs/publish/$branch")
        echo "Pushed '$branch' ($sha, $ahead commit(s) on top of main) to $testing. comin on $test_host applies it within a few minutes with nixos-rebuild test (a reboot, or the daily reset of $testing to main, undoes it). Verify on the host over SSH: \`journalctl -u comin --since -30min | grep -E 'commit $sha|deployment ended|error'\` must show the commit deployed without error, then check the change itself. Nothing is merged: open the pull request with git_publish when the test passes."
        exit 0
      fi

      # No --force and no '+': GitHub refuses anything but a fast-forward.
      if ! out=$(git -C "$mirror" push --porcelain "$remote" "refs/publish/$branch:refs/heads/$branch" 2>&1); then
        fail "push of '$branch' to $slug was rejected (if it diverged on GitHub, start a new branch): $(tail -3 <<<"$out")"
      fi

      api() {
        curl -sS --fail-with-body -H "Authorization: Bearer $token" \
          -H "Accept: application/vnd.github+json" -H "X-GitHub-Api-Version: 2022-11-28" "$@"
      }
      owner=''${slug%%/*}
      existing=$(api "https://api.github.com/repos/$slug/pulls?state=open&head=$owner:$branch" | jq -r '.[0].html_url // empty')
      note=""
      [ -n "$dirty" ] && note=" Uncommitted changes in the clone were not published."
      if [ -n "$existing" ]; then
        echo "Pushed $ahead commit(s) on $branch to $slug; the open pull request is updated: $existing.$note"
        exit 0
      fi
      footer="Opened by Hermes''${origin:+ ($origin)} with git_publish."
      response=$(jq -n --arg title "$title" --arg head "$branch" --arg base "$base" \
        --arg body "$body"$'\n\n---\n'"$footer" --argjson draft "$draft" \
        '{title: $title, head: $head, base: $base, body: $body, draft: $draft}' \
        | api -X POST -d @- "https://api.github.com/repos/$slug/pulls") \
        || fail "pushed $branch, but opening the pull request failed: $(jq -r '.message // .' <<<"$response" 2>/dev/null | head -3)"
      echo "Pushed $ahead commit(s) on $branch to $slug and opened $(jq -r .html_url <<<"$response").$note"
    '';
  };
in
{
  options.services.hermes-git-publish = {
    enable = lib.mkEnableOption "the git_publish tool for sandboxed Hermes profiles";
    profiles = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [
        "worker"
        "builder"
      ];
      description = ''
        Hermes profiles that get the plugin ("default" is the main profile).
        Nix-generated profile configs must also enable it (see the header).
      '';
    };
    repos = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ "${configVars.handle}/nix-config" ];
      defaultText = lib.literalExpression ''[ "''${configVars.handle}/nix-config" ]'';
      description = "GitHub repos (owner/name) a clone's origin may be. The App must be installed on them.";
    };
    branchPrefix = lib.mkOption {
      type = lib.types.strMatching "[A-Za-z0-9._-]+/";
      default = "hermes/";
      description = "Every published branch must start with this (or be a card branch, below), so the default branch never can.";
    };
    projectBranchPrefixes = lib.mkOption {
      type = lib.types.listOf (lib.types.strMatching "[A-Za-z0-9._-]+/");
      default = lib.optionals systemMode (
        map (name: "${name}/") (builtins.attrNames osConfig.services.hermes-system.projects.repos)
      );
      defaultText = lib.literalMD "`<name>/` for each of hermes-system's `projects.repos`, in system mode";
      description = ''
        Also accepted: the branches Hermes itself names for a card linked to a
        project, `<project slug>/<card id>[-<title>]`, but only with these
        prefixes and only when a card id (`t_` and hex) follows.
      '';
    };
    testDeploy = {
      repo = lib.mkOption {
        type = lib.types.str;
        default = "${configVars.handle}/nix-config";
        defaultText = lib.literalExpression ''"''${configVars.handle}/nix-config"'';
        description = "The repository whose `testing-<host>` branches comin watches.";
      };
      hosts = lib.mkOption {
        type = lib.types.listOf (lib.types.strMatching "[A-Za-z0-9._-]+");
        default = [ ];
        example = [ "durin" ];
        description = ''
          Hosts whose `testing-<host>` branch git_test_deploy may push. List
          only hosts where comin's testing branch is enabled and that the
          worker can reach to verify the result.
        '';
      };
      frozenOptions = lib.mkOption {
        type = lib.types.listOf (lib.types.strMatching "[A-Za-z0-9_.-]+");
        default = [ "services.kanidm.provision" ];
        description = ''
          NixOS options (paths under `config.`) a test deploy may not change
          on any test host: the tool evaluates each on main and on the branch
          and refuses if they differ. For settings whose temporary change
          can't be undone cleanly; the default is kanidm's provisioning, which
          deletes the clients and groups that leave it.
        '';
      };
    };
    appId = lib.mkOption {
      type = lib.types.either lib.types.ints.positive lib.types.str;
      default = configVars.github.app.id;
      defaultText = lib.literalExpression "configVars.github.app.id";
      description = "GitHub App ID.";
    };
    installationId = lib.mkOption {
      type = lib.types.either lib.types.ints.positive lib.types.str;
      default = configVars.github.app.installationId;
      defaultText = lib.literalExpression "configVars.github.app.installationId";
      description = "The App's installation on the account that owns `repos`.";
    };
    appKeySecret = lib.mkOption {
      type = lib.types.str;
      default = "homelab/hermes/github-app-key";
      description = "sops key holding the App's private key (PEM).";
    };
    keyFile = lib.mkOption {
      type = lib.types.str;
      default =
        if systemMode then
          osConfig.sops.secrets.${cfg.appKeySecret}.path
        else
          config.sops.secrets.${cfg.appKeySecret}.path;
      defaultText = lib.literalExpression "the decrypted appKeySecret (the system's copy when services.hermes-system is on)";
      description = "Path of the App's private key at run time.";
    };
    sshKey = lib.mkOption {
      type = lib.types.str;
      default =
        config.services.hermes-build-team.sshKey or "${config.home.homeDirectory}/.ssh/id_agent_worker";
      defaultText = lib.literalExpression "services.hermes-build-team.sshKey";
      description = "Private key for the SSH login as the worker user (the one the profiles' terminals use).";
    };
    package = lib.mkOption {
      type = lib.types.package;
      readOnly = true;
      default = publish;
      defaultText = lib.literalMD "the `hermes-git-publish` script";
      description = "The command the tool runs.";
    };
  };

  config = lib.mkIf cfg.enable {
    # In system mode hermes-system.nix decrypts the key for the service user.
    sops.secrets = lib.mkIf (!systemMode) { ${cfg.appKeySecret} = { }; };

    services.hermes-agent.hermesHomeFiles = lib.mkMerge (
      map (
        name:
        let
          dir = if name == "default" then "plugins/git-publish" else "profiles/${name}/plugins/git-publish";
        in
        {
          "${dir}/__init__.py" = ../../../hermes-plugins/git-publish/__init__.py;
          "${dir}/plugin.yaml" = ../../../hermes-plugins/git-publish/plugin.yaml;
          "${dir}/config.json" = (pkgs.formats.json { }).generate "git-publish-config.json" {
            command = lib.getExe publish;
            branch_prefix = cfg.branchPrefix;
            project_branch_prefixes = cfg.projectBranchPrefixes;
            test_hosts = cfg.testDeploy.hosts;
            inherit (cfg) repos;
          };
        }
      ) cfg.profiles
    );
  };
}
