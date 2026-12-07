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

When config.json lists `test_hosts`, a second tool, git_test_deploy, sends a
branch to `testing-<host>` instead, where comin applies it with
`nixos-rebuild test` so the change can be checked on a real machine before the
pull request is opened.

git_pr_reply answers review comments on a pull request this tool opened; the
host's hermes-pr-watch hands those comments to a follow-up card.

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


def _test_schema(hosts: list[str]) -> dict[str, Any]:
    return {
        "name": "git_test_deploy",
        "description": (
            "Try a nix-config branch on a real machine before opening its pull request: pushes the "
            "branch to 'testing-<host>' on GitHub, and comin on that host applies it within a few "
            "minutes with nixos-rebuild test (a reboot, or the daily reset of that branch, undoes it). "
            "The branch must be committed and rebased onto the current origin/main, and must follow "
            "the same naming rules as git_publish. Refused if another test is still on that host's "
            "testing branch. Then verify over SSH: comin's journal (`journalctl -u comin`) must show "
            f"the pushed commit deployed without error, then check the change itself. Nothing is merged. Hosts: {', '.join(hosts)}."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "repo_path": {
                    "type": "string",
                    "description": "Absolute path of the nix-config clone in your shell (run `pwd` in it).",
                },
                "branch": {"type": "string", "description": "Local branch to test (as for git_publish)."},
                "host": {"type": "string", "enum": hosts, "description": "Machine to apply it on."},
            },
            "required": ["repo_path", "branch", "host"],
        },
    }


def _reply_schema() -> dict[str, Any]:
    return {
        "name": "git_pr_reply",
        "description": (
            "Reply to review feedback on the open pull request of one of your branches (one that "
            "git_publish opened). Give reply_to (the comment id your card lists) to answer an inline "
            "review comment in its thread; leave it out to post a general comment on the pull request. "
            "To change code, commit and call git_publish on the same branch first, then reply saying "
            "what changed."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "repo_path": {"type": "string", "description": "Absolute path of the git clone in your shell."},
                "branch": {"type": "string", "description": "The pull request's branch."},
                "body": {"type": "string", "description": "The reply (Markdown)."},
                "reply_to": {
                    "type": "integer",
                    "description": "Id of the inline review comment to answer (optional).",
                },
            },
            "required": ["repo_path", "branch", "body"],
        },
    }


def _origin() -> str:
    profile = (os.environ.get("HERMES_PROFILE") or "").strip()
    task = (os.environ.get("HERMES_KANBAN_TASK") or "").strip()
    parts = [f"profile {profile}" if profile else "", f"card {task}" if task else ""]
    return ", ".join(p for p in parts if p)


def _run(cmd: list[str], body: str, tool: str) -> str:
    try:
        out = subprocess.run(cmd, input=body, capture_output=True, text=True, timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return json.dumps({"error": f"{tool} timed out after {TIMEOUT_SECONDS} s; nothing is known to be pushed."})
    except OSError as exc:
        return json.dumps({"error": f"{tool} could not run: {exc}"})
    text = "\n".join(s for s in (out.stdout.strip(), out.stderr.strip()) if s)
    return json.dumps({"result": text} if out.returncode == 0 else {"error": text or f"exit {out.returncode}"})


def _card_args() -> list[str]:
    profile = (os.environ.get("HERMES_PROFILE") or "").strip()
    task = (os.environ.get("HERMES_KANBAN_TASK") or "").strip()
    return ["--card", task, "--profile", profile]


def _handle_reply(args: dict, **_: Any) -> str:
    cfg = _config()
    cmd = [
        cfg["command"],
        "--repo-path", str(args.get("repo_path", "")),
        "--branch", str(args.get("branch", "")),
        "--comment",
        "--origin", _origin(),
    ]
    if args.get("reply_to") not in (None, ""):
        cmd += ["--reply-to", str(args["reply_to"])]
    return _run(cmd, str(args.get("body", "")), "git_pr_reply")


def _handle_test(args: dict, **_: Any) -> str:
    cfg = _config()
    cmd = [
        cfg["command"],
        "--repo-path", str(args.get("repo_path", "")),
        "--branch", str(args.get("branch", "")),
        "--test-host", str(args.get("host", "")),
        "--origin", _origin(),
    ]
    return _run(cmd, "", "git_test_deploy")


def _handle(args: dict, **_: Any) -> str:
    cfg = _config()
    cmd = [
        cfg["command"],
        "--repo-path", str(args.get("repo_path", "")),
        "--branch", str(args.get("branch", "")),
        "--title", str(args.get("title", "")),
        "--base", str(args.get("base") or "main"),
        "--origin", _origin(),
        *_card_args(),
    ]
    if args.get("draft"):
        cmd.append("--draft")
    return _run(cmd, str(args.get("body", "")), "git_publish")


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
    reply = _reply_schema()
    ctx.register_tool(
        name="git_pr_reply",
        toolset="git_publish",
        schema=reply,
        handler=_handle_reply,
        description=reply["description"],
        emoji="💬",
    )
    hosts = _config().get("test_hosts") or []
    if hosts:
        test = _test_schema(hosts)
        ctx.register_tool(
            name="git_test_deploy",
            toolset="git_publish",
            schema=test,
            handler=_handle_test,
            description=test["description"],
            emoji="🧪",
        )
