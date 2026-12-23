# worktree-integrity: read-only board check — does every active card's
# worktree still match what the card assumes (branch, base, write access;
# L31/L36/L39), and does any finished card's worktree still hold its branch
# (L41, the t_8762c27f shape that deadlocks follow-up cards at spawn)?
#
# Provenance (noted here as the wiring card asked): the script and its
# offline test suite were delivered by kanban cards, not written for this
# package —
#   t_4c75878c: the original worktree-integrity.sh (checks 1-5) and its
#     offline test suite.
#   t_ebef1f5a: v1.1 — the sqlite3-CLI separator fix (SEP=$(printf '\x1f');
#     the literal $'\x1f' text made the deployed CLI path read 0 cards and
#     report green) plus the L41 stale-worktree check and tests T14-T22.
# Both files below are copied verbatim from t_ebef1f5a's workspace
# (/var/lib/hermes-projects/.kanban-workspaces/t_ebef1f5a/; sha256 verified
# at copy time); the repo's shfmt/end-of-file pre-commit hooks then
# reformatted the two shell scripts — formatting only, and the offline
# suite runs at build time against exactly these files. known.txt is new
# here: the empty baseline (no suppressions) the board watch runs with.
#
# The bin entry is the board-watch adapter: the watch unit's PATH has no git
# (and the script also wants the sqlite3 CLI or python3, plus findutils), so
# it puts the runtimeInputs on PATH; it passes --quiet; and it forwards ONLY
# finding and note lines (PR #48 review): the watch treats every output line
# as an alert key, and the per-card FAIL verdict lines carry a commit count
# that changes on every worker commit, so they re-alert an unchanged
# finding — and verdict lines survive known.txt suppression, so accepted
# findings would keep paging. The script's exit code (0 none / 1 findings /
# 2 could not run) is kept. Run directly (share/), the script prints its
# full documented output and honours --db/--repo/--known/--as like its
# --help says.
#
# The adapter also bridges KANBAN_DB to HERMES_KANBAN_DB: both watch units
# set KANBAN_DB (user mode: hermes-board-watch.nix; system mode:
# hermes-system.nix), while the script reads HERMES_KANBAN_DB and falls back
# to $HOME/.hermes/kanban.db — which the system-mode unit's HOME (the state
# dir) does not hold. Without the bridge the check would exit 2 ("could not
# run") every cycle. An explicit HERMES_KANBAN_DB or a --db argument still
# wins; the delivered script itself is untouched.

{
  lib,
  stdenvNoCC,
  makeWrapper,
  bash,
  coreutils,
  findutils,
  git,
  gnugrep,
  gnused,
  python3,
  sqlite,
}:

stdenvNoCC.mkDerivation (finalAttrs: {
  pname = "worktree-integrity";
  version = "1.3";

  src = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ./worktree-integrity.sh
      ./test-worktree-integrity.sh
      ./test-adapter.sh
      ./known.txt
    ];
  };

  # Everything the script calls at run time, and everything the offline test
  # suite needs to build its synthetic repos (git), read a board (sqlite3 CLI
  # or python3's sqlite3 module) and parse ids (coreutils/findutils/grep/sed).
  # T14 — the sqlite3-CLI separator regression — needs the sqlite3 CLI on
  # PATH; without it the suite skips that one test, so it is here deliberately.
  nativeBuildInputs = [
    makeWrapper
    bash
    coreutils
    findutils
    git
    gnugrep
    gnused
    python3
    sqlite
  ];

  dontBuild = true;

  # The offline suite against the source script — byte-identical to what gets
  # installed. Synthetic repos, worktrees and board DBs under the build's
  # tmp; no network; nothing live touched.
  doCheck = true;
  checkPhase = ''
    runHook preCheck
    # The test suite runs the script directly, whose #!/usr/bin/env bash
    # shebang has no /usr/bin/env inside the build sandbox; point it at the
    # store bash (host runs keep the env shebang working either way).
    patchShebangs worktree-integrity/
    ${bash}/bin/bash worktree-integrity/test-worktree-integrity.sh
    runHook postCheck
  '';

  installPhase = ''
    runHook preInstall

    install -Dm 0555 worktree-integrity/worktree-integrity.sh \
      $out/share/worktree-integrity/worktree-integrity.sh
    # The script picks up known.txt next to itself (board-checks convention),
    # so it lives beside the script, not in bin/.
    install -Dm 0444 worktree-integrity/known.txt \
      $out/share/worktree-integrity/known.txt
    install -Dm 0555 worktree-integrity/test-worktree-integrity.sh \
      $out/share/worktree-integrity/test-worktree-integrity.sh
    install -Dm 0555 worktree-integrity/test-adapter.sh \
      $out/share/worktree-integrity/test-adapter.sh

    # The board-watch adapter (see the header): runtimeInputs on PATH,
    # KANBAN_DB bridge, --quiet, and ONLY finding and note lines forwarded
    # (verdict lines re-alert on every worker commit and survive known.txt
    # suppression — PR #48 review). The script's exit code (0 none /
    # 1 findings / 2 could not run) is kept.
    mkdir -p $out/bin
    cat > $out/bin/worktree-integrity.sh <<EOF
    #!/usr/bin/env bash
    # Board-watch adapter for worktree-integrity — see the header of this
    # package's default.nix for why --quiet and the summary filter live here.
    export PATH="${
      lib.makeBinPath [
        bash
        coreutils
        findutils
        git
        gnugrep
        gnused
        python3
        sqlite
      ]
    }:\$PATH"
    # Both watch units set KANBAN_DB; the script reads HERMES_KANBAN_DB.
    # Bridge (see the header); an explicit HERMES_KANBAN_DB or --db wins.
    # Unbraced variables on purpose: in the unquoted heredoc below the
    # backslash-dollar becomes a plain dollar for the generated script,
    # and the adapter runs without set -u, so unset means empty.
    if [ -n "\$KANBAN_DB" ] && [ -z "\$HERMES_KANBAN_DB" ]; then
      export HERMES_KANBAN_DB="\$KANBAN_DB"
    fi
    output=\$("$out/share/worktree-integrity/worktree-integrity.sh" --quiet "\$@")
    rc=\$?
    printf '%s\n' "\$output" | ${lib.getExe gnugrep} -E '^(L31|L36|L39|L41|branch|workspace|repo|note) '
    exit \$rc
    EOF
    chmod 0555 $out/bin/worktree-integrity.sh

    # Same sandbox story as checkPhase: the suite (run against these files by
    # installCheckPhase) executes the installed script directly.
    patchShebangs $out/share/worktree-integrity/ $out/bin/

    runHook postInstall
  '';

  # The suite against the BUILT script (and the built known.txt), plus the
  # adapter's output-filter test against the BUILT bin entry: the
  # acceptance bar for the wiring, checked at build time.
  doInstallCheck = true;
  installCheckPhase = ''
    runHook preInstallCheck
    ${bash}/bin/bash $out/share/worktree-integrity/test-worktree-integrity.sh
    ${bash}/bin/bash $out/share/worktree-integrity/test-adapter.sh "$out/bin/worktree-integrity.sh"
    runHook postInstallCheck
  '';

  meta = with lib; {
    description = "Read-only board check: card worktree integrity (L31/L36/L39) and stale worktrees (L41)";
    mainProgram = "worktree-integrity.sh";
    platforms = platforms.unix;
  };
})
