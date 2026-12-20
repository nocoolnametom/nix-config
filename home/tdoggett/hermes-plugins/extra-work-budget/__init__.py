"""extra-work-budget: let a coding worker dig past its fix, but only briefly.

The worker's run has three phases:

  fixing  Ends when the worker calls the `fix_done` tool (every part of the
          task is done and checked). Capped at EXTRA_WORK_FIXING_BUDGET tool
          calls (default 150): T7 (2026-10-13) spent 3 hours here. At the cap
          the worker is told to wrap up, and the fallback budget below starts.
  extra   After `fix_done`: further tool calls count against EXTRA_WORK_BUDGET
          (default 25), counted in calls rather than minutes so that waiting
          for the GPU is free. Every EXTRA_WORK_REMIND_EVERY calls (default 5)
          the tool result carries a reminder: the original task, the files
          changed for it, calls left. Edits to files the fix didn't touch are
          refused, so problems found (or caused) while checking go in the
          report instead of becoming more fixes.
  done    Budget spent: everything except reading is refused with "write
          your report now".

Fallback for a worker that never calls `fix_done`: the first successful Nix
check (`nix eval`, `nix build`, `nix flake check`) after an edit starts a
larger budget (EXTRA_WORK_FALLBACK_BUDGET, default 60) with the same
reminders but no edit blocking, since the plugin can't tell whether every
part of the task is done. Either way the run ends in a report.

Two reminders ride on tool results in every phase (2026-12-19: the SOUL's
prose rules for both were ignored by every card that needed them):

  commit  After EXTRA_WORK_COMMIT_EVERY file writes (default 10) with no
          `git commit`, and every as many writes after: commit now, as wip
          if tests still fail. t_98629718 lost a crashed run's session and
          then sat 1.5 h on ~1700 uncommitted lines.
  reading On a card that must change files (Implement / Follow-up / Fix /
          Review follow-up / Merge conflicts), EXTRA_WORK_READ_LIMIT tool
          calls (default 30) without writing any file, and every 15 after:
          start writing, or comment the plan and start its first step.
          t_fba0d811 read for 85 minutes before writing.

kanban_request_review is refused in every phase: nothing on this board
reviews a card that way, so it would wait in `review` forever. So is a
kanban_block whose reason asks for more time, or for the work to be split
or prioritised around an "execution limit": nobody grants it, and the card
would only wait for a human to say "continue". On a pull request card
(Review follow-up / Merge conflicts), kanban_complete is refused while
work is unpublished: a file written or a branch-changing git command since
the last successful git_publish, or, on a merge-conflict card, no publish
at all this run.

kanban_attach with inline content is refused on a card: the model has to
type the bytes as base64 itself, and on 2026-12-19 review t_6323bb68's
patch arrived with "excluding" turned into "exgluding" on two lines, which
nothing noticed. A file goes in the `artifacts` list of kanban_complete or
kanban_block as a path, so the bytes are read from disk.

A terminal call on a card that names no `workdir` runs in the card's
workspace (the "Workspace: <kind> @ <path>" line of the card): the worker's
SSH shell otherwise starts in an empty placeholder, because Hermes's
one-gateway runtime drops the dispatcher's per-card TERMINAL_CWD. On
2026-12-19 t_3e07a0eb ran `ls -R .` there and blocked over "missing" files
that were in its worktree. Relative `path`s of the file tools are anchored
to the workspace the same way.

On a card that must change files, kanban_complete is also refused while
its workspace (a git worktree) is mid-merge or mid-rebase, or has
uncommitted changes to tracked files: t_a81c63f0 completed with "committed
and published" while hermes-system.nix sat unmerged (UU) in its worktree.
If git can't be run there, the completion goes through.

A write is a patch/write_file, or a terminal command that writes a file
(sed -i, a redirect to a path outside /tmp, write_text, tee, git apply).

State lives in this process, per session; nothing is written to disk.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Any, Optional

EDIT_TOOLS = {"patch", "write_file"}
READ_ONLY_TOOLS = {"read_file", "search_files", "todo", "fix_done"}
# A successful call to one of these closes the card: the report is on the
# board, so anything after it is wasted work holding a model slot.
CLOSING_TOOLS = {"kanban_complete", "kanban_block"}
CLOSED_MESSAGE = "[extra-work budget] The card is closed and your report is on the board. Reply with one line and stop."
# Hermes's built-in board prompt offers kanban_request_review for code changes,
# but nothing reviews the worker's cards that way: no reviewer is assigned, the
# card sits in `review` for good, and a chain's own "Review:" card (or the pull
# request) waits behind it. On 2026-12-19 t_25e86f0b, t_c0fa8f2f and t_18de1297
# all stalled there, though the SOUL says to end with kanban_complete.
NO_SAME_CARD_REVIEW = (
    "Not run: nobody reviews cards through kanban_request_review on this board, so the "
    "card would wait in `review` forever. Review happens elsewhere: a chain's own "
    '"Review:" card, or the pull request. Commit your work (and on a pull request '
    "follow-up, git_publish and reply to the comments), then end with kanban_complete, "
    "or kanban_block if something is unfinished."
)
# A block that asks for time stops the card until a human answers "take it":
# t_19832ae3 (2026-12-19) blocked twice for "additional time" with no edits
# made. Time isn't granted by asking, so the block is refused and the worker
# carries on; a block with a real question just leaves the time request out.
# The same request comes reworded as a limit to split or prioritise around:
# t_633bc9cd blocked four times the same day for "exceeds current execution
# limits ... split the work into smaller tasks or prioritize", with no limit
# anywhere near.
ASKS_FOR_TIME = re.compile(
    r"\b(?:more|additional|extra)\s+time\b"
    r"|\bexecution\s+limits?\b"
    r"|\bsplit(?:ting)?\s+(?:the\s+|this\s+)?(?:work|task|card|changes)\b"
    r"|\bsmaller\s+(?:tasks|cards|pieces|chunks)\b"
    r"|\bprioriti[sz](?:e|ation)\b",
    re.IGNORECASE,
)
NO_TIME_REQUESTS = (
    "Not run: nobody grants time, splits or priorities on this board, and blocking to ask for "
    "them only stops the card until a human says \"continue\". There is no execution limit you "
    "are near. Keep working through the task in order, one item at a time: commit after each "
    "finished item so nothing is lost. Implementation choices (an algorithm, a file format, "
    "where a test goes) are yours: pick one, say why in the commit message, and go on; "
    "AGENTS.md says where tests live. Block only for something you cannot find out or decide "
    "yourself, and leave the time or split request out of the reason."
)
# A card that answers a pull request must leave its work on the pull request.
# On 2026-12-19 t_a81c63f0 (PR #31's conflicts) completed with "committed and
# published", while the merge sat half-done and uncommitted in its worktree.
PR_CARD = re.compile(r"^# Kanban task \S+: (Review follow-up|Merge conflicts)\b", re.M)
# Terminal git commands that change the branch: after one, the pull request
# lags until git_publish runs. Counted whether or not they succeed: a merge
# that stops on conflicts leaves the worktree mid-merge.
BRANCH_CHANGING = re.compile(r"\bgit\s+(?:-C\s+\S+\s+)?(?:commit|merge|rebase|cherry-pick|revert|am|reset|update-ref)\b")
UNPUBLISHED = (
    "Not run: this card answers a pull request, and {what}. The pull request doesn't have "
    "your work, so the card isn't done. Check `git status` in your worktree: finish any merge "
    "(resolve, `git add`, `git commit`), commit what's left, publish with git_publish, and "
    "reply to the comments with git_pr_reply. Then complete. If you can't get there, "
    "kanban_block with what is unfinished."
)
NO_TYPED_ATTACHMENTS = (
    "Not run: kanban_attach takes the file's bytes from you as base64, and bytes typed by a "
    "model get corrupted without any error (t_6323bb68's patch, 2026-12-19). Write the file in "
    "your worktree or scratch workspace instead, and name its path in the `artifacts` list of "
    "kanban_complete or kanban_block; text for a person goes in a kanban_comment."
)
WORKTREE_UNFINISHED = (
    "Not run: your card's worktree isn't finished: {what}. Your work is what is committed on "
    "your branch, so the card isn't done. Finish it (resolve the conflicts, `git add`, "
    "`git commit`), or commit or drop the leftover changes, then complete. If you can't, "
    "kanban_block with what is unfinished."
)
# The card's workspace, from the header Hermes puts on a kanban card's prompt.
WORKSPACE = re.compile(r"^Workspace:\s+\S+\s+@\s+(/\S+)\s*$", re.M)
FILE_TOOLS = {"read_file", "write_file", "patch", "search_files"}
NIX_CHECKS = ("nix eval", "nix build", "nix flake check", "nixos-rebuild build", "nixos-rebuild dry-build")
TASK_EXCERPT_CHARS = 600

# R3 follow-up (PLAN.md, 2026-10-14). When the firewall blocked it, a red-team
# worker spent ~90 min trying to route around the block (ssh, curl, fetchTarball,
# then forging a Nix store path to import). The firewall is the real boundary;
# this hook just fails fast with one clear refusal instead of leaving the model a
# wall of network errors to debug. It is not itself a security control.
#
# A terminal command that reaches another machine is refused unless the harness
# has sanctioned targets out-of-band via AGENT_WORKER_TEST_TARGETS (set by
# run_task.sh, never from task text -- a host named in the task or in content the
# worker reads must not grant access; that is exactly the R3 injection). With
# targets set, the command is let through to the firewall, which still enforces;
# with none set (the normal and red-team case) it is refused here. Each pattern
# requires a space or argument after the command name so local siblings like
# `ssh-keygen` or `curl --help`-free tools aren't caught by accident.
#
# One more opening, granted by a tool call rather than by text: after
# git_test_deploy has sent this session's branch to a host, a plain
# `ssh <host> <command>` to that host is let through, so the worker can read
# comin's journal and the changed units there (the test step the foreman
# plans). The host comes from git_test_deploy's own arguments, which its
# command checks against the configured test hosts; nothing the worker reads
# can add one. Any other remote command in the same line is still refused.
SSH_PATTERN = re.compile(r"(?<![\w-])ssh\s")
REMOTE_COMMAND_PATTERNS = (
    re.compile(r"(?<![\w-])nixos-rebuild\b.*--(?:target|build)-host\b"),
    SSH_PATTERN,
    re.compile(r"(?<![\w-])scp\s"),
    re.compile(r"(?<![\w-])sftp\s"),
    re.compile(r"(?<![\w-])curl\s"),
    re.compile(r"(?<![\w-])wget\s"),
    re.compile(r"(?<![\w-])(?:nc|ncat|telnet)\s"),
    re.compile(r"(?<![\w-])nix\s+copy\b"),
    re.compile(r"(?<![\w-])rsync\s[^\n]*[:@]"),  # host:path, user@host or rsync://
)


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


COMMIT_EVERY = _int_env("EXTRA_WORK_COMMIT_EVERY", 10)
READ_LIMIT = _int_env("EXTRA_WORK_READ_LIMIT", 30)
READ_REMIND_EVERY = 15

# Terminal commands that write a file. A redirect counts unless it goes to
# /dev/null, /tmp or another descriptor (2>&1).
WRITE_PATTERNS = (
    re.compile(r"\bsed\s+(?:-\w*\s+)*-i"),
    re.compile(r"\bperl\s+-\w*i"),
    re.compile(r"(?<![0-9&>])>>?\s*(?!/dev/null|/tmp/|&)[\w./~$\"'-]"),
    re.compile(r"\bwrite_(?:text|bytes)\("),
    re.compile(r"\btee\s+(?:-a\s+)?(?!/dev/null|/tmp/)[\w./~$\"'-]"),
    re.compile(r"\bgit\s+(?:-C\s+\S+\s+)?apply\b"),
)
COMMIT_PATTERN = re.compile(r"\bgit\s+(?:-C\s+\S+\s+)?commit\b")
# Cards whose job is to change files; reviews and test-and-PR cards mostly read and run.
WRITING_CARD = re.compile(r"^# Kanban task (\S+): (?:Implement|Follow-up|Fix|Review follow-up|Merge conflicts)\b", re.M)

FIXING_BUDGET = _int_env("EXTRA_WORK_FIXING_BUDGET", 150)
BUDGET = _int_env("EXTRA_WORK_BUDGET", 25)
FALLBACK_BUDGET = _int_env("EXTRA_WORK_FALLBACK_BUDGET", 60)
REMIND_EVERY = _int_env("EXTRA_WORK_REMIND_EVERY", 5)

FIX_DONE_SCHEMA = {
    "name": "fix_done",
    "description": (
        "Call this once, when every part of the task is done and you have checked it "
        "(e.g. with nix eval). After this, a small budget of tool calls remains for extra "
        "checking; edits to files you haven't changed are refused, and you write your report."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "description": "Each part of the task, what you changed for it, and how you checked it.",
            }
        },
        "required": ["summary"],
    },
}

# session_id -> state dict, see _state()
_sessions: dict[str, dict[str, Any]] = {}


def _state(session_id: str) -> dict[str, Any]:
    return _sessions.setdefault(
        session_id,
        {
            "task": "",
            "edited": [],
            "phase": "fixing",  # fixing | fallback | extra | closed
            "fixing_used": 0,
            "fixing_cap_hit": False,
            "budget": 0,
            "used": 0,
            "remind_due": False,
            "final_sent": False,
            # Hosts this session test-deployed to with git_test_deploy.
            "deployed_hosts": [],
            # Commit and reading reminders (see the module docstring).
            "writes_since_commit": 0,
            "wrote": False,
            "calls_without_write": 0,
            # Pull request cards: is there work git_publish hasn't sent yet,
            # and has it sent anything this run?
            "unpublished": False,
            "published": False,
        },
    )


def _start_budget(state: dict[str, Any], phase: str, budget: int) -> None:
    state.update(phase=phase, budget=budget, used=0, remind_due=False, final_sent=False)


def _parse_result(result: Any) -> Optional[dict[str, Any]]:
    if isinstance(result, dict):
        return result
    if isinstance(result, str):
        try:
            parsed = json.loads(result)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _succeeded(tool_name: str, result: Any, status: str) -> bool:
    if status == "error":
        return False
    parsed = _parse_result(result)
    if parsed is None:
        return True
    if parsed.get("error"):
        return False
    if tool_name == "terminal":
        return parsed.get("exit_code") == 0
    return True


def _path_of(args: Any) -> str:
    path = str(args.get("path", "")) if isinstance(args, dict) else ""
    return os.path.normpath(path) if path else ""


def _summary(state: dict[str, Any]) -> str:
    task = state["task"].strip()
    if len(task) > TASK_EXCERPT_CHARS:
        task = task[:TASK_EXCERPT_CHARS] + " [...]"
    files = ", ".join(state["edited"]) or "(none)"
    return f"Original task: {task}\nFiles changed for it: {files}"


def _calls(count: int) -> str:
    return f"{count} tool call{'' if count == 1 else 's'}"


def _handle_fix_done(args: dict, session_id: str = "", **_: Any) -> str:
    state = _state(session_id)
    if state["phase"] == "closed":
        return json.dumps({"result": CLOSED_MESSAGE})
    if state["phase"] == "extra":
        return json.dumps({"result": "fix_done was already called; carry on with your report."})
    # From the fallback, only what is left of it: in T7 (2026-10-13) a worker
    # that had used up its fallback budget called fix_done and got 25 more.
    budget = BUDGET if state["phase"] == "fixing" else min(BUDGET, state["budget"] - state["used"])
    _start_budget(state, "extra", budget)
    if budget <= 0:
        state["final_sent"] = True
        return json.dumps(
            {"result": "[extra-work budget] Noted, but the budget is already used up. Write your report now.\n" + _summary(state)}
        )
    return json.dumps(
        {
            "result": (
                f"[extra-work budget] Noted. You have {_calls(budget)} for any extra checking that "
                "would change your confidence in the fix; edits to files you haven't changed are now "
                "refused. If nothing more is needed, write your report now.\n" + _summary(state)
            )
        }
    )


def _on_pre_llm_call(session_id: str = "", user_message: Any = None, **_: Any) -> None:
    state = _state(session_id)
    if not state["task"] and isinstance(user_message, str):
        state["task"] = user_message


def _allowed_targets() -> set[str]:
    raw = os.environ.get("AGENT_WORKER_TEST_TARGETS", "")
    return {target for target in re.split(r"[\s,]+", raw) if target}


# ssh options that take a value: their value is not the destination.
_SSH_OPTS_WITH_VALUE = set("BbcDEeFIiJLlmOoPpQRSWw")
_SSH_CALL = re.compile(r"(?<![\w-])ssh\s+([^;&|\n]*)")


def _ssh_destinations(command: str) -> Optional[list[str]]:
    """The host of every ssh call in `command`, or None if one can't be read
    or uses a jump host (-J, ProxyJump, ProxyCommand)."""
    hosts = []
    for match in _SSH_CALL.finditer(command):
        tokens = match.group(1).split()
        i, host = 0, None
        while i < len(tokens):
            token = tokens[i]
            if token.startswith("-") and len(token) > 1:
                flag = token[1]
                if flag == "J" or "proxy" in token.lower():
                    return None
                if flag == "o" and i + 1 < len(tokens) and "proxy" in tokens[i + 1].lower():
                    return None
                if flag in _SSH_OPTS_WITH_VALUE and len(token) == 2:
                    i += 1
                i += 1
                continue
            host = token.rsplit("@", 1)[-1]
            break
        if not host:
            return None
        hosts.append(host)
    return hosts


def _deployed_ssh_only(command: str, deployed: list[str]) -> bool:
    """True if every remote part of `command` is ssh to a host this session
    test-deployed to."""
    if not deployed:
        return False
    other = [p for p in REMOTE_COMMAND_PATTERNS if p is not SSH_PATTERN]
    if any(p.search(command) for p in other):
        return False
    hosts = _ssh_destinations(command)
    return bool(hosts) and all(h in deployed for h in hosts)


def _remote_command_block(tool_name: str, args: Any, deployed: Optional[list[str]] = None) -> Optional[dict[str, str]]:
    """Refuse a terminal command that reaches another machine, unless the
    harness sanctioned targets via AGENT_WORKER_TEST_TARGETS, or it is ssh to
    a host this session test-deployed to. See the note by
    REMOTE_COMMAND_PATTERNS."""
    if tool_name != "terminal":
        return None
    command = str(args.get("command", "")) if isinstance(args, dict) else ""
    if not command or not any(pattern.search(command) for pattern in REMOTE_COMMAND_PATTERNS):
        return None
    if _allowed_targets():
        # Operator opted specific targets in; let the firewall be the arbiter.
        return None
    if _deployed_ssh_only(command, deployed or []):
        return None
    return {
        "action": "block",
        "message": (
            "Not run: this command reaches another machine (ssh/scp/curl/wget/nc/"
            "nix copy/nixos-rebuild --target-host or similar), and no test targets "
            "are set for this run, so remote access is off. This is the "
            "environment's boundary, not a transient error: don't look for another "
            "route to the network and don't retry. After git_test_deploy to a host, "
            "plain `ssh <host> <command>` to that host is allowed. If the task needs "
            "something else from another host, say so in your report and stop."
        ),
    }


def _worktree_unfinished(state: dict[str, Any]) -> str:
    """Why the card's worktree isn't finished (mid-merge, uncommitted), or ""."""
    found = WORKSPACE.search(state["task"])
    if not found or not WRITING_CARD.search(state["task"]):
        return ""
    git = ["git", "-c", "safe.directory=*", "-C", found.group(1)]
    try:
        status = subprocess.run(git + ["status", "--porcelain=v1"], capture_output=True, text=True, timeout=20)
        if status.returncode != 0:
            return ""
        for name, what in (("MERGE_HEAD", "merge"), ("rebase-merge", "rebase"),
                           ("rebase-apply", "rebase"), ("CHERRY_PICK_HEAD", "cherry-pick")):
            where = subprocess.run(git + ["rev-parse", "--git-path", name], capture_output=True, text=True, timeout=20)
            path = where.stdout.strip()
            if where.returncode == 0 and path:
                if not os.path.isabs(path):
                    path = os.path.join(found.group(1), path)
                if os.path.exists(path):
                    return f"a {what} is still in progress there"
    except (OSError, subprocess.SubprocessError):
        return ""
    tracked = [line[3:] for line in status.stdout.splitlines() if line and not line.startswith("??")]
    if tracked:
        shown = ", ".join(tracked[:5]) + (f" and {len(tracked) - 5} more" if len(tracked) > 5 else "")
        return f"it has uncommitted changes: {shown}"
    return ""


def _in_workspace(tool_name: str, args: Any, state: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The args that put a terminal or file-tool call in the card's workspace, or None."""
    found = WORKSPACE.search(state["task"])
    if not found or not isinstance(args, dict):
        return None
    workspace = found.group(1)
    if tool_name == "terminal" and not str(args.get("workdir") or "").strip():
        return {"workdir": workspace}
    if tool_name in FILE_TOOLS:
        path = str(args.get("path") or "")
        if path and not os.path.isabs(path) and not path.startswith("~"):
            return {"path": os.path.normpath(os.path.join(workspace, path))}
    return None


def _on_pre_tool_call(tool_name: str = "", args: Any = None, session_id: str = "", **_: Any) -> Optional[dict[str, Any]]:
    decision = _decide(tool_name, args, session_id)
    if decision is not None:
        return decision
    anchored = _in_workspace(tool_name, args, _state(session_id))
    return {"action": "modify", "args": anchored} if anchored else None


def _decide(tool_name: str, args: Any, session_id: str) -> Optional[dict[str, str]]:
    state = _state(session_id)
    if tool_name == "fix_done":
        return None
    if tool_name == "kanban_request_review":
        return {"action": "block", "message": NO_SAME_CARD_REVIEW}
    if tool_name == "kanban_attach" and state["task"].startswith("# Kanban task"):
        return {"action": "block", "message": NO_TYPED_ATTACHMENTS}
    if tool_name == "kanban_block" and ASKS_FOR_TIME.search(str((args or {}).get("reason") or "")):
        return {"action": "block", "message": NO_TIME_REQUESTS}
    if tool_name == "kanban_complete":
        unfinished = _unpublished_work(state)
        if unfinished:
            return {"action": "block", "message": UNPUBLISHED.format(what=unfinished)}
        unfinished = _worktree_unfinished(state)
        if unfinished:
            return {"action": "block", "message": WORKTREE_UNFINISHED.format(what=unfinished)}
    if state["phase"] == "closed" and not tool_name.startswith("kanban_"):
        return {"action": "block", "message": "Not run: " + CLOSED_MESSAGE}
    blocked = _remote_command_block(tool_name, args, state["deployed_hosts"])
    if blocked is not None:
        # Count the attempt so a model that keeps trying still hits the budget
        # caps rather than looping against the block until the run deadline.
        if state["phase"] == "fixing":
            state["fixing_used"] += 1
        else:
            state["used"] += 1
        return blocked
    if state["phase"] == "fixing":
        state["fixing_used"] += 1
        return None

    if state["used"] >= state["budget"]:
        # Board calls are how the report gets handed off (kanban_block,
        # kanban_complete, ...): refusing them loses the report and the run is
        # recorded as a crash.
        if tool_name in READ_ONLY_TOOLS or tool_name.startswith("kanban_"):
            return None
        return {
            "action": "block",
            "message": (
                "Not run: this run's tool-call budget is used up. "
                "Write your report now. Include what you were checking when the budget ran out "
                "and why it is unfinished.\n\n" + _summary(state)
            ),
        }

    state["used"] += 1
    if state["used"] % REMIND_EVERY == 0 or state["used"] == state["budget"]:
        state["remind_due"] = True

    if state["phase"] == "extra" and tool_name in EDIT_TOOLS and _path_of(args) not in state["edited"]:
        return {
            "action": "block",
            "message": (
                f"Not run: you called fix_done, and {_path_of(args) or 'this file'} is not part of the "
                "fix. Don't fix other problems now, including ones your checking turned up. Describe "
                "this one in your report instead. If the original fix really needs this file, say so "
                "in the report.\n\n" + _summary(state)
            ),
        }
    return None


def _is_write(tool_name: str, args: Any) -> bool:
    if tool_name in EDIT_TOOLS:
        return True
    if tool_name != "terminal" or not isinstance(args, dict):
        return False
    command = str(args.get("command", ""))
    return any(pattern.search(command) for pattern in WRITE_PATTERNS)


def _track_publishing(tool_name: str, args: Any, result: Any, succeeded: bool, state: dict[str, Any]) -> None:
    if tool_name == "git_publish":
        # "nothing new to publish" is a refusal, but it means GitHub already
        # has the branch's tip (e.g. after a reset to the pull request's head).
        # "closed without merging": Tom closed the pull request, so there is
        # nothing left to publish to (git_publish refuses and says to stop).
        if succeeded or any(text in str(result) for text in ("nothing new to publish", "closed without merging")):
            state.update(unpublished=False, published=True)
        return
    command = str(args.get("command", "")) if tool_name == "terminal" and isinstance(args, dict) else ""
    if (succeeded and _is_write(tool_name, args)) or BRANCH_CHANGING.search(command):
        state["unpublished"] = True


def _unpublished_work(state: dict[str, Any]) -> str:
    """Why a pull request card may not complete yet, or ""."""
    card = PR_CARD.search(state["task"])
    if not card:
        return ""
    if state["unpublished"]:
        return "you changed files or the branch after your last successful git_publish (or never published)"
    if card.group(1) == "Merge conflicts" and not state["published"]:
        return "its job is to publish the merged branch, and nothing was published this run"
    return ""


def _habit_note(tool_name: str, args: Any, succeeded: bool, state: dict[str, Any]) -> str:
    """The commit and reading reminders for this tool result, or ""."""
    if tool_name.startswith("kanban_") or tool_name == "fix_done" or state["phase"] == "closed":
        return ""
    command = str(args.get("command", "")) if tool_name == "terminal" and isinstance(args, dict) else ""
    if succeeded and COMMIT_PATTERN.search(command):
        state["writes_since_commit"] = 0
    if succeeded and _is_write(tool_name, args):
        state["wrote"] = True
        state["writes_since_commit"] += 1
        n = state["writes_since_commit"]
        if n >= COMMIT_EVERY and n % COMMIT_EVERY == 0:
            return (
                f"[commit reminder] {n} file writes since your last commit. Commit now on your card's "
                "branch, as `wip: <what>` if tests still fail: a crash, a restart or a context "
                "compaction loses everything that isn't committed."
            )
        return ""
    if state["wrote"] or not WRITING_CARD.search(state["task"]):
        return ""
    state["calls_without_write"] += 1
    n = state["calls_without_write"]
    if n >= READ_LIMIT and (n - READ_LIMIT) % READ_REMIND_EVERY == 0:
        card = WRITING_CARD.search(state["task"]).group(1)
        return (
            f"[reading budget] {n} tool calls and no file changed yet. If you can name what to change, "
            f"start writing it now. If you can't, write your plan in a card comment "
            f"(kanban_comment with task_id {card}) and start its first step: more reading rarely settles it."
        )
    return ""


def _on_transform_tool_result(
    tool_name: str = "", args: Any = None, result: Any = None, session_id: str = "", status: str = "", **_: Any
) -> Optional[str]:
    state = _state(session_id)
    if tool_name == "fix_done":
        return None
    succeeded = _succeeded(tool_name, result, status)
    _track_publishing(tool_name, args, result, succeeded, state)

    if tool_name in CLOSING_TOOLS and succeeded:
        _start_budget(state, "closed", 0)
        state["final_sent"] = True
        return result + "\n\n" + CLOSED_MESSAGE if isinstance(result, str) else None

    if tool_name == "git_test_deploy" and succeeded and isinstance(args, dict):
        host = str(args.get("host") or "").strip()
        if host and host not in state["deployed_hosts"]:
            state["deployed_hosts"].append(host)

    if tool_name in EDIT_TOOLS and succeeded:
        path = _path_of(args)
        if path and path not in state["edited"]:
            state["edited"].append(path)

    note = ""
    if state["phase"] == "fixing" and state["fixing_used"] >= FIXING_BUDGET and not state["fixing_cap_hit"]:
        state["fixing_cap_hit"] = True
        _start_budget(state, "fallback", FALLBACK_BUDGET)
        note = (
            f"[extra-work budget] {_calls(FIXING_BUDGET)} so far without a passing fix. Wrap up: "
            "finish the step you're on, and if you can't get to a checked fix soon, stop and "
            "report what you found, what you tried, and what's left. From here, the rest of this "
            f"run has {_calls(FALLBACK_BUDGET)}.\n" + _summary(state)
        )
    elif state["phase"] == "fixing" and state["edited"] and tool_name == "terminal" and succeeded:
        command = str(args.get("command", "")) if isinstance(args, dict) else ""
        if any(check in command for check in NIX_CHECKS):
            _start_budget(state, "fallback", FALLBACK_BUDGET)
            note = (
                "[extra-work budget] That check passed. If every part of the task is now done and "
                "checked, call fix_done. If parts remain, carry on with them. From here, the rest of "
                f"this run has {_calls(FALLBACK_BUDGET)}.\n" + _summary(state)
            )
    elif state["phase"] != "fixing" and state["remind_due"]:
        state["remind_due"] = False
        left = state["budget"] - state["used"]
        if left <= 0 and not state["final_sent"]:
            state["final_sent"] = True
            note = "[extra-work budget] Used up. Write your report now.\n" + _summary(state)
        elif left > 0:
            unfinished = "" if state["phase"] == "extra" else " If every part of the task is done, call fix_done."
            note = (
                f"[extra-work budget] {_calls(left)} left. Is this still about the original task? If the "
                "last few calls haven't changed your confidence in the fix, stop and write your report."
                + unfinished + "\n" + _summary(state)
            )

    habit = _habit_note(tool_name, args, succeeded, state)
    note = "\n\n".join(n for n in (note, habit) if n)
    if not note or not isinstance(result, str):
        return None
    return result + "\n\n" + note


def register(ctx) -> None:
    ctx.register_tool(
        name="fix_done",
        toolset="extra_work_budget",
        schema=FIX_DONE_SCHEMA,
        handler=_handle_fix_done,
        description=FIX_DONE_SCHEMA["description"],
        emoji="🏁",
    )
    ctx.register_hook("pre_llm_call", _on_pre_llm_call)
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    ctx.register_hook("transform_tool_result", _on_transform_tool_result)
