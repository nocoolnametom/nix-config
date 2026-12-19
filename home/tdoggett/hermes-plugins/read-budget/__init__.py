"""read-budget: bound file reads per card, enforced by a counter.

Workers (t_738d54b1 reported 3 runs and 1h+ spent re-reading the same code)
spend too much budget reading before editing. This plugin counts reads:

  - read_file calls, and
  - terminal commands that read files (cat/sed/head/tail/grep/rg/less/more/nl/wc/stat/file)

and enforces, per session (per card):

  - at most MAX_PER_PATH (default 2) reads of the same path without an
    intervening edit of that path. The second read is allowed but carries a
    reminder naming the new question it must answer; the third is refused.
  - at most DISTINCT_PRE_EDIT_BUDGET (default 12) distinct files before the
    first edit of the card.
  - at most TOTAL_BUDGET (default 20) reads overall.

After the budget is hit, further reads are refused with a message that asks
the worker to write a plan (what it will read/edit and why) or call fix_done.
Edits (patch/write_file) reset the per-path counter for that path: a file that
changed may be re-read.

State lives in this process, per session; nothing is written to disk.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Optional

EDIT_TOOLS = {"patch", "write_file"}
# Commands that read a file. Matched as the first token of a pipeline segment.
READ_CMDS = {"cat", "sed", "head", "tail", "grep", "rg", "less", "more", "nl", "wc", "stat", "file", "head"}
# Segments split on these operators.
SPLIT_RE = re.compile(r"\s*(?:\|\||&&|;|\|)\s*")
FLAG_RE = re.compile(r"^-")


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


DISTINCT_PRE_EDIT_BUDGET = _int_env("READ_BUDGET_DISTINCT", 12)
TOTAL_BUDGET = _int_env("READ_BUDGET_TOTAL", 20)
MAX_PER_PATH = _int_env("READ_BUDGET_PER_PATH", 2)

_sessions: dict[str, dict[str, Any]] = {}


def _state(session_id: str) -> dict[str, Any]:
    return _sessions.setdefault(
        session_id,
        {
            "path_reads": {},        # path -> count since last edit of that path
            "distinct": [],          # first-seen distinct paths, in order (pre-first-edit counts)
            "total_reads": 0,
            "edited": [],            # paths successfully edited
            "blocked": 0,            # times an edit was blocked (for the report)
        },
    )


def _norm(path: str) -> str:
    # Resolve to absolute normalized path based on current working directory
    return os.path.abspath(os.path.normpath(path))


def _path_of_read_file(args: Any) -> str:
    path = str(args.get("path", "")) if isinstance(args, dict) else ""
    return _norm(path) if path else ""


def _paths_from_command(command: str) -> list[str]:
    # Split the command into pipeline segments and extract file operands.
    # Use shlex to respect quoting, then treat any token that refers to an existing file as a read operand.
    import shlex
    paths: list[str] = []
    for segment in SPLIT_RE.split(command):
        try:
            tokens = shlex.split(segment)
        except ValueError:
            # Fallback to simple split if shlex fails (unlikely)
            tokens = segment.split()
        if not tokens:
            continue
        # Skip env assignments like FOO=bar
        while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
            tokens.pop(0)
        if not tokens:
            continue
        cmd = tokens[0].rsplit("/", 1)[-1]
        if cmd not in READ_CMDS:
            continue
        for token in tokens[1:]:
            # Skip option flags (e.g., -n, -e)
            if token.startswith('-'):
                continue
            # If the token looks like a file path (contains a slash), count it.
            if '/' in token:
                paths.append(_norm(token))
    # Do NOT deduplicate; each occurrence counts toward total reads.
    return paths


def _read_paths(tool_name: str, args: Any) -> list[str]:
    if tool_name == "read_file":
        p = _path_of_read_file(args)
        return [p] if p else []
    if tool_name == "terminal" and isinstance(args, dict):
        return _paths_from_command(str(args.get("command", "")))
    return []


def _has_first_edit(state: dict[str, Any]) -> bool:
    return bool(state["edited"])


def _check(state: dict[str, Any], paths: list[str]) -> Optional[dict[str, str]]:
    """Return a block dict if any of paths would exceed the budget."""
    if not paths:
        return None
    if state["total_reads"] + len(paths) > TOTAL_BUDGET:
        return _plan_block(state, f"{TOTAL_BUDGET} reads already done (or would be), the total budget")
    if not _has_first_edit(state):
        new_distinct = [p for p in paths if p not in state["distinct"]]
        if len(state["distinct"]) + len(new_distinct) > DISTINCT_PRE_EDIT_BUDGET:
            return _plan_block(
                state,
                f"{DISTINCT_PRE_EDIT_BUDGET} distinct files read before the first edit (or would be)",
            )
    for p in paths:
        if state["path_reads"].get(p, 0) >= MAX_PER_PATH:
            return _plan_block(state, f"{MAX_PER_PATH} reads of {p} without an intervening edit")
    return None


def _plan_block(state: dict[str, Any], reason: str) -> dict[str, str]:
    return {
        "action": "block",
        "message": (
            f"Not run: file reads are budgeted per card and {reason}. "
            "Write a plan in your reply — what to read, in which order, and the question each "
            "read answers — then carry on, or call fix_done. A re-read must name the new question "
            "it answers. Do not keep reading past this point."
        ),
    }


def _on_pre_tool_call(tool_name: str = "", args: Any = None, session_id: str = "", **_: Any) -> Optional[dict[str, str]]:
    state = _state(session_id)
    paths = _read_paths(tool_name, args)
    if not paths:
        return None
    blocked = _check(state, paths)
    if blocked is not None:
        state["blocked"] += 1
        return blocked
    # Count the read (once per call, not once per path, for totals): a single
    # cat of 3 files is one tool call but 3 path-reads; count it as path reads.
    for p in paths:
        state["path_reads"][p] = state["path_reads"].get(p, 0) + 1
        if p not in state["distinct"]:
            state["distinct"].append(p)
    state["total_reads"] += len(paths)
    return None


def _paths_from_result(tool_name: str, args: Any, result: Any) -> list[str]:
    return _read_paths(tool_name, args)


def _succeeded(result: Any, status: str = "") -> bool:
    if status == "error":
        return False
    if isinstance(result, dict):
        if result.get("error"):
            return False
        return True
    if isinstance(result, str):
        try:
            parsed = json.loads(result)
        except ValueError:
            return True
        return isinstance(parsed, dict) and not parsed.get("error")
    return True


def _on_transform_tool_result(
    tool_name: str = "", args: Any = None, result: Any = None, session_id: str = "", status: str = "", **_: Any
) -> Optional[str]:
    state = _state(session_id)
    edited = _path_of_edit(args, tool_name)
    if tool_name in EDIT_TOOLS and edited:
        if not _succeeded(result, status):
            return None  # a failed edit changed nothing; don't reset the counter
        # A file that changed may be re-read: reset its per-path count.
        if edited in state["path_reads"]:
            state["path_reads"][edited] = 0
        if edited not in state["edited"]:
            state["edited"].append(edited)
        # Reset total reads and distinct file budget after an edit
        state["total_reads"] = 0
        state["distinct"] = []
        return None
    paths = _paths_from_result(tool_name, args, result)
    if not paths or not isinstance(result, str):
        return None
    notes = []
    for p in paths:
        n = state["path_reads"].get(p, 0)
        if n == 2:
            notes.append(
                f"[read-budget] 2nd read of {p} without an intervening edit. "
                "Name the new question this read answers; if it has none, stop reading."
            )
    if not notes:
        return None
    return result + "\n\n" + "\n".join(notes)


def _path_of_edit(args: Any, tool_name: str) -> str:
    if isinstance(args, dict) and tool_name in EDIT_TOOLS:
        path = str(args.get("path", ""))
        return _norm(path) if path else ""
    return ""


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    ctx.register_hook("transform_tool_result", _on_transform_tool_result)
