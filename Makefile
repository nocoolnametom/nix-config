###############################################################################
#
#  nix-config — local checks
#
#  Run these manually before `jj git push` since jj 0.41 does not invoke
#  git's pre-push hook (see home/tdoggett/common/optional/jj.nix).
#
#  Targets shell out via `nix develop -c` so they pick up the correct
#  pre-commit version and the generated .pre-commit-config.yaml from the
#  devShell, even when invoked from outside it.
#
###############################################################################

.DEFAULT_GOAL := help
.NOTPARALLEL:   check

.PHONY: help check check-fast check-eval fmt ship

# NIX_SECRETS_PATH (set for the sandboxed agent-worker, which can't download):
# take the nix-secrets input from that local checkout instead of the locked
# revision, which an older branch may pin to one the store doesn't have.
# nix-config-eval-all reads the same variable.
NIX_DEVELOP := nix develop $(if $(NIX_SECRETS_PATH),--override-input nix-secrets path:$(NIX_SECRETS_PATH))

# Auto-derive the per-system `eval-*` hook IDs so `check-fast`/`check` skip
# the serial pre-commit eval-* hooks (we run them in parallel via
# nix-config-eval-all instead). Tracks added/removed hosts automatically.
# Empty if .pre-commit-config.yaml hasn't been generated yet (run `nix develop`
# once to create it).
SLOW_HOOKS := $(shell grep -oE '"eval-[A-Za-z0-9-]+"' .pre-commit-config.yaml 2>/dev/null | tr -d '"' | sort -u | paste -sd, -)

help:
	@echo "nix-config — local checks (run before 'jj git push')"
	@echo ""
	@echo "  make check       Format/lint + per-system nix eval (parallel)"
	@echo "  make check-fast  Format/lint only — skip the slow per-system eval"
	@echo "  make check-eval  Per-system nix eval only (parallel; clear failures)"
	@echo "  make fmt         Auto-format .nix (nixfmt) and shell (shfmt) files"
	@echo "  make ship        check, rebuild this host (darwin- or nixos-rebuild), move main to @, jj git push"

# Full validation: format/lint first (fast, fails early on format issues),
# then parallel per-machine eval. `.NOTPARALLEL` above keeps make from
# trying to interleave them with `make -jN`.
check: check-fast check-eval

check-fast:
	SKIP="$(SLOW_HOOKS)" $(NIX_DEVELOP) -c pre-commit run --hook-stage pre-push --all-files

# Parallel eval of every nixos, darwin and standalone home-manager configuration. See shell.nix
# (`nix-config-eval-all`) for the runner.
check-eval:
	$(NIX_DEVELOP) -c nix-config-eval-all

fmt:
	nix fmt -- .
	-$(NIX_DEVELOP) -c pre-commit run --hook-stage pre-push --all-files shfmt

# "It's good, ship it": the manual pre-push hook. jj still has no hook support
# (jj-vcs/jj#405), so this chains what would otherwise be typed by hand and stops
# at the first failure. The rebuild is darwin-rebuild on the Mac and nixos-rebuild
# elsewhere, both for this host's flake output. On the Linux hosts comin would
# deploy the same commit a couple of minutes after the push anyway; rebuilding
# first just surfaces a failure here instead of in a Pushover alert.
ship: check
	@if [ "$$(uname -s)" = Darwin ]; then \
	  sudo darwin-rebuild switch; \
	else \
	  sudo nixos-rebuild switch --flake .#$$(hostname); \
	fi
	jj bookmark move main
	jj git push
