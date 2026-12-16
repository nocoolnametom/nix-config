---
name: nocoolnametom-deploy
description: How a nix-config change gets from a card's branch to the homelab hosts - checks, test deploys, pull requests and what to verify after. Use for any card that changes nix-config.
---

# Getting a nix-config change deployed

This skill is declared in nix-config (`home/tdoggett/skills/nocoolnametom-deploy/`),
and every rebuild of barliman puts that copy back. Don't edit it here: a
correction to it is a nix-config change like any other.

## How changes reach hosts

- Every host runs comin, which deploys the repo's `main` branch by itself.
  Only Tom merges to `main`. You never push to `main`, never force-push,
  never delete a remote branch.
- You never run `nixos-rebuild` on any host, and never rsync a tree to
  one. Whatever runs `nixos-rebuild` is root there; your SSH accounts
  have no sudo on purpose (agent-target.nix).
- Your work is a commit on the card's own branch. `git_publish` pushes it
  and opens the pull request; after the merge, comin deploys it.

## Checks before a branch goes anywhere

Follow the repo's AGENTS.md. In short:

- `nix develop -c true` once per fresh worktree (it writes the hook config),
  then `make check-fast` and `make check-eval`. Both must pass.
- Never bypass the commit hooks (`--no-verify`, `core.hooksPath`,
  `PREK_ALLOW_NO_CONFIG=1`). A hook that fails is a finding to fix or
  report, not an obstacle.
- Never `nix flake check`: it evaluates every host in one process and
  once took 60 GB on barliman.
- Evaluating builds nothing. Build what changed; for a unit, its unit file:
  `nix build --no-link '.#nixosConfigurations.<host>.config.systemd.units."<unit>.service".unit'`.
- Flakes see only files git knows: `git add` a new file before building.

## Testing on a host before the pull request

- `git_test_deploy` pushes the branch to `testing-<host>`; that host's comin
  applies it with `nixos-rebuild test`, which a reboot or the daily reset
  undoes. It allows only the hosts it names when it refuses one.
- After it, SSH to that host (read-only) and check: comin's journal shows
  the commit deployed, no unit failed, then the change itself. On a host
  with a live service, test on copies or a scratch directory, never on the
  service's own queue or state, and leave the service as you found it.
- **barliman is never a test host.** Deploying it restarts Hermes and kills
  the card doing the test, and the tool refuses it. That is the design, not
  a broken tool: don't push `testing-barliman` another way, and don't ask
  Tom to deploy it for you. For a change only barliman can show (Hermes,
  its MCP servers, its profiles, its plugins), build what changed and run
  it from the Nix store with fake inputs: a fake token file, scratch
  directories, never barliman's live secrets or state. Then open the pull
  request and list under "checked after merge" what only the live deploy
  can show (a secret's owner and mode, the gateway loading a server). Those
  are checked on barliman once comin has deployed the merge.

## Secrets

Never create, edit or decrypt secrets. When a change needs one, name the
sops key, its owner and mode, and the shape of its value (e.g. 64 hex
characters from `openssl rand -hex 32`). Tom adds it to nix-secrets; the
branch then updates the `nix-secrets` input in `flake.lock`.

## Pitfalls that still hold

- Home Manager user units use systemd's sections:
  `Unit.Description`, `Service = { ExecStart = ...; }`, `Install.WantedBy`.
  There is no `systemd.user.envVariables`; per-unit environment goes in
  `Service.Environment`.
- Nothing is on `PATH` by default and there is no `/bin/bash`. Scripts start
  with `#!/usr/bin/env bash` and get tools from nixpkgs (`runtimeInputs`,
  `nix shell`). A durable tool is a package in `pkgs/`.
- Hermes `config.yaml` is a three-way merge of Nix's defaults with the live
  file. A key Nix stops declaring is deleted from the live file if it still
  holds the value Nix wrote, so a branch that drops a key another branch
  added removes it on deploy.
- `hermes-agent.service` has a private `/tmp`: sockets under the real `/tmp`
  aren't visible from your shell.
