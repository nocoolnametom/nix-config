"""no-progress-watchdog: catch a card's model that keeps busy without progress.

The host-side stall-watch (team skill) measures idle gaps in the session
store - it catches a model that *stopped answering*. This plugin catches the
opposite: a model that keeps answering but makes no progress. Only an
in-process hook sees each turn as it happens, so this is a complement to, not
a duplicate of, stall-watch.

Two rules, both keyed per run (session_id):

  no-progress turns (N)
      A turn makes progress iff, after the model has had its turn, it wrote a
      file (patch/write_file) or a tool returned output not seen earlier in
      this run. N progress-free turns in a row means the model is going in
      circles - re-reading, re-polling, re-running the same check.

  repeated call (K)
      The exact same (tool, args) returning the exact same output K times in a
      row is a loop: the model gets the same answer and asks again.

Escalation is "one nudge, then stop": the first violation injects a reminder
of the task and asks for a different approach. If the model violates again
after the nudge, the plugin records a clear, rule-specific stop reason and
refuses every further tool call with that reason, so the run ends carrying it
and the card blocks on the board with it instead of burning time to the run
deadline.

N and K are read from a ``config.json`` beside this file, falling back to
``_DEFAULTS`` (the Nix deployment can write that file to tune them without a
code change).

The rules only apply inside a dispatched card (HERMES_KANBAN_TASK set); a
human driving a profile from the CLI is not affected, matching the other
guard plugins.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Sensible defaults; a config.json beside this file (or the Nix deployment)
# overrides them.
_DEFAULTS = {
    # N: progress-free turns in a row before the first nudge.
    "progress_free_turns": 3,
    # K: identical (tool, args, output) in a row before the first nudge.
    "repeats": 3,
}

# A successful "file write" - progress by itself.
_WRITE_TOOLS = {"patch", "write_file", "apply_patch"}


def _config() -> dict[str, Any]:
    """Settings from a config.json beside this file, merged over _DEFAULTS."""
    data: dict[str, Any] = {}
    config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    try:
        if os.path.exists(config_path):
            with open(config_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                data = loaded
    except Exception as exc:
        logger.warning("no-progress-watchdog: bad config.json (%s); using defaults", exc)
    cfg = dict(_DEFAULTS)
    for key in _DEFAULTS:
        value = data.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            cfg[key] = value
    return cfg


def _own_task() -> str:
    return (os.environ.get("HERMES_KANBAN_TASK") or "").strip()


def _digest(value: Any) -> str:
    """Stable short digest of arbitrary (possibly dict/list) hook input."""
    try:
        canonical = json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError):
        canonical = repr(value)
    return hashlib.sha256(canonical.encode("utf-8", "replace")).hexdigest()[:32]


class _State:
    """Per-run watchdog state (module-level so it survives across hook calls)."""

    __slots__ = (
        "free_streak", "wrote_this_turn", "seen_outputs",
        "last_call", "last_output", "repeat_count",
        "nudged", "task", "blocked_reason", "pending_context",
    )

    def __init__(self) -> None:
        self.free_streak = 0
        self.wrote_this_turn = False
        self.seen_outputs = set()
        self.last_call = None          # (tool_name, args_digest)
        self.last_output = None        # output_digest
        self.repeat_count = 0
        self.nudged = False
        self.task = ""
        self.blocked_reason = ""
        self.pending_context = ""


_STATES: dict[str, _State] = {}


def _state(session_id: str) -> _State:
    key = session_id or "default"
    state = _STATES.get(key)
    if state is None:
        state = _State()
        _STATES[key] = state
    return state


def _task_brief(state: _State, user_message: Any) -> str:
    """The task the worker is working on, for the nudge reminder."""
    if not state.task:
        if isinstance(user_message, str) and user_message.strip():
            state.task = user_message.strip()
        else:
            state.task = (os.environ.get("HERMES_KANBAN_TITLE") or "").strip()
    return state.task or "(no task brief recorded yet)"


def _nudge(state: _State, rule: str, detail: str) -> str:
    state.nudged = True
    state.free_streak = 0  # one clean try after the nudge before we stop
    state.repeat_count = 0
    return (
        f"[no-progress-watchdog] {rule} You are going in circles: {detail}\n"
        f"Original task: {_task_brief(state, None)}\n"
        "Take a genuinely different approach, or, if you truly cannot proceed, post a "
        "comment on the card (kanban_comment) stating exactly what blocks you and call "
        "kanban_block - do not repeat the same action again."
    )


def _stop(state: _State, rule: str, detail: str) -> str:
    state.blocked_reason = (
        f"no-progress-watchdog: {rule} the no-progress watchdog stopped this run: {detail} "
        "It had already been nudged once and still made no progress, so the run ends here "
        "instead of burning time to the deadline."
    )
    return state.blocked_reason


def _on_pre_llm_call(
    session_id: str = "",
    user_message: Any = None,
    **_: Any,
) -> Optional[dict[str, str]]:
    """Turn-level no-progress check (N), plus the delivery of any nudge/stop
    context queued by the repeat rule (K) during the previous turn.

    Runs once per LLM turn (before the model is called). The previous turn's
    tool results are already observed, so we decide whether that turn made
    progress. A returned ``context`` is injected into the user message of the
    turn about to start.
    """
    if not _own_task():
        return None
    state = _state(session_id)
    _task_brief(state, user_message)

    # A queued nudge/stop from the repeat rule goes out first (it is more
    # specific than the turn-level one).
    if state.pending_context:
        context = state.pending_context
        state.pending_context = ""
        return {"context": context}

    n = _config()["progress_free_turns"]
    made_progress = state.wrote_this_turn
    state.wrote_this_turn = False  # consumed for this turn

    if not made_progress and state.free_streak >= n:
        if state.nudged:
            context = _stop(
                state, "no-progress turns.",
                f"{state.free_streak} turns in a row wrote no file and returned no new "
                "tool output.",
            )
        else:
            context = _nudge(
                state, "no-progress turns detected.",
                f"{state.free_streak} turns in a row wrote no file and returned no new "
                "tool output.",
            )
        return {"context": context}

    return None


def _on_transform_tool_result(
    tool_name: str = "",
    args: Any = None,
    result: Any = None,
    session_id: str = "",
    status: str = "",
    **_: Any,
) -> None:
    """Observe each tool result: feed both rules.

    No-progress rule: a file write is progress; a tool output never seen
    before this run is progress; anything else (no write, seen output) is not.
    Repeat rule (K): the same (tool, args) with the same output K times in a
    row queues a nudge, then a stop.
    """
    if not _own_task():
        return None
    if status == "error":
        return None  # an error is neither progress nor a clean repeat
    state = _state(session_id)

    output_digest = _digest(result)
    call_key = (tool_name, _digest(args))

    # --- repeat rule (K) ---------------------------------------------------
    if call_key == state.last_call and output_digest == state.last_output:
        state.repeat_count += 1
    else:
        state.last_call = call_key
        state.last_output = output_digest
        state.repeat_count = 1

    k = _config()["repeats"]
    if state.repeat_count >= k and not state.blocked_reason:
        detail = (
            f"the same {tool_name or 'tool'} call with the same arguments returned the "
            f"same output {state.repeat_count} times in a row."
        )
        if state.nudged:
            state.pending_context = _stop(state, "repeated call.", detail)
        else:
            state.pending_context = _nudge(state, "repeated call detected.", detail)

    # --- no-progress rule: did this turn make progress? --------------------
    if tool_name in _WRITE_TOOLS:
        state.wrote_this_turn = True
        state.free_streak = 0
    elif output_digest not in state.seen_outputs:
        state.seen_outputs.add(output_digest)
        state.free_streak = 0  # new output = the model learned something
    else:
        state.free_streak += 1


def _on_pre_tool_call(
    tool_name: str = "",
    args: Any = None,
    session_id: str = "",
    **_: Any,
) -> Optional[dict[str, str]]:
    """Once the watchdog has stopped the run, refuse every further tool call
    so the run actually ends with the reason instead of looping on to the
    run deadline."""
    if not _own_task():
        return None
    state = _state(session_id)
    if state.blocked_reason:
        return {
            "action": "block",
            "message": (
                state.blocked_reason
                + " Stop looping: write a short report of where you got stuck and call "
                  "kanban_block with the specific reason."
            ),
        }
    return None


def register(ctx) -> None:
    ctx.register_hook("pre_llm_call", _on_pre_llm_call)
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    ctx.register_hook("transform_tool_result", _on_transform_tool_result)
