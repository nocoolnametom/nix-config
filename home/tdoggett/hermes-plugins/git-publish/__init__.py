"""git-publish: push a branch from the sandbox to GitHub and open a pull request.

The agent's shell runs as a sandbox user with no network and no credentials,
so it can commit but never push. This tool runs in the Hermes process on the
host instead and calls the `command` named in config.json beside this file
(written by Nix), which:

  1. checks the clone's `origin` is an allowed GitHub repo and the branch name
     starts with the allowed prefix (so never the default branch);
  2. pulls the branch's new commits out of the sandbox as a git bundle over
     the same SSH login the terminal uses;
  3. pushes them with a GitHub App installation token (one hour), never with
     --force: a branch that diverged on GitHub is refused;
  4. opens a pull request, or reports the one already open for that branch.

The rules live in that command, not here, so they hold however it is called.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

TIMEOUT_SECONDS = 600


def _config() -> dict[str, Any]:
    return json.loads(Path(__file__).with_name("config.json").read_text())


def _schema() -> dict[str, Any]:
    cfg = _config()
    prefix = cfg.get("branch_prefix", "")
    repos = ", ".join(cfg.get("repos", [])) or "none"
    card_branches = (
        " A card's own worktree branch (e.g. 'nix-config/t_1234abcd-short-topic', which Hermes "
        "names for cards linked to a project) is accepted as it is."
        if cfg.get("project_branch_prefixes")
        else ""
    )
    return {
        "name": "git_publish",
        "description": (
            "Push a branch of your git clone to GitHub and open a pull request for it. Your shell "
            "has no network, so this is the only way to publish work. First commit your work on a "
            f"local branch whose name starts with '{prefix}' (e.g. '{prefix}t_1234abcd-short-topic')."
            f"{card_branches} Uncommitted changes are not published. Calling it again after more commits on the same "
            "branch updates the same pull request. It never pushes the base branch and never "
            f"force-pushes. Allowed repositories: {repos}."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "repo_path": {
                    "type": "string",
                    "description": "Absolute path of the git clone in your shell (run `pwd` in it).",
                },
                "branch": {
                    "type": "string",
                    "description": f"Local branch to publish: starts with '{prefix}', or is your card's own worktree branch.",
                },
                "title": {"type": "string", "description": "Pull request title."},
                "body": {
                    "type": "string",
                    "description": "Pull request description: what changed, why, and how it was checked.",
                },
                "base": {
                    "type": "string",
                    "description": "Branch the pull request targets (default: main).",
                },
                "draft": {
                    "type": "boolean",
                    "description": "Open the pull request as a draft (default: false).",
                },
            },
            "required": ["repo_path", "branch", "title", "body"],
        },
    }


def _origin() -> str:
    profile = (os.environ.get("HERMES_PROFILE") or "").strip()
    task = (os.environ.get("HERMES_KANBAN_TASK") or "").strip()
    parts = [f"profile {profile}" if profile else "", f"card {task}" if task else ""]
    return ", ".join(p for p in parts if p)


def _handle(args: dict, **_: Any) -> str:
    cfg = _config()
    cmd = [
        cfg["command"],
        "--repo-path", str(args.get("repo_path", "")),
        "--branch", str(args.get("branch", "")),
        "--title", str(args.get("title", "")),
        "--base", str(args.get("base") or "main"),
        "--origin", _origin(),
    ]
    if args.get("draft"):
        cmd.append("--draft")
    try:
        out = subprocess.run(
            cmd,
            input=str(args.get("body", "")),
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return json.dumps({"error": f"git_publish timed out after {TIMEOUT_SECONDS} s; nothing is known to be published."})
    except OSError as exc:
        return json.dumps({"error": f"git_publish could not run: {exc}"})
    text = "\n".join(s for s in (out.stdout.strip(), out.stderr.strip()) if s)
    return json.dumps({"result": text} if out.returncode == 0 else {"error": text or f"exit {out.returncode}"})


def register(ctx) -> None:
    schema = _schema()
    ctx.register_tool(
        name="git_publish",
        toolset="git_publish",
        schema=schema,
        handler=_handle,
        description=schema["description"],
        emoji="🚀",
    )
