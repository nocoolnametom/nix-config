"""build-team-guards: board rules the build team's instructions alone didn't hold.

Loaded by every role of the Hermes build team
(home/tdoggett/common/optional/services/hermes-build-team.nix). Each rule
answers a failure from the first full run, the manga-ingest project
(2026-12-03):

  review goes to QA
          kanban_request_review's `reviewer` is optional, and without it the
          review is dispatched back to the card's own profile. The builder and
          the lead both left it out, approved their own work, and QA never saw
          the project. A missing reviewer, or one naming the caller itself, is
          rewritten to `qa` (the QA profile's own calls are left alone).

  no waiting on your own children
          The lead created a test-update card with its own running card in
          `parents`, then tried to make that card a parent of its own: a cycle.
          Workers have no tool to remove a link, so both cards stalled until a
          human fixed the board. kanban_create with the caller's card in
          `parents`, and kanban_link with the caller's card as the parent, are
          refused with the way to do it instead.

  a retrospective for every finished project
          The weekly retro mixes projects together and can be days late.
          When QA completes (passes) an "Integrate: <slug>" card, a
          "Retro: project <slug>" card is created for the retro profile, once
          per project (idempotency key), so the team learns from each
          project while it is fresh. A failure here is logged and never
          affects QA's verdict.

The rules only apply inside a dispatched card (HERMES_KANBAN_TASK set); a
human driving a profile from the CLI is not affected.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Optional

REVIEWER = "qa"
QA_PROFILE = REVIEWER
logger = logging.getLogger(__name__)


def _own_task() -> str:
    return (os.environ.get("HERMES_KANBAN_TASK") or "").strip()


def _own_profile() -> str:
    profile = (os.environ.get("HERMES_PROFILE") or "").strip()
    if profile:
        return profile
    # Fallback: profiles live at <hermes home>/profiles/<name>.
    home = (os.environ.get("HERMES_HOME") or "").rstrip("/")
    parent, name = os.path.split(home)
    return name if os.path.basename(parent) == "profiles" else ""


def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value.strip()]
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value]
    return []


def _on_pre_tool_call(tool_name: str = "", args: Any = None, **_: Any) -> Optional[dict[str, Any]]:
    task = _own_task()
    if not task:
        return None
    args = args if isinstance(args, dict) else {}

    if tool_name == "kanban_request_review":
        profile = _own_profile()
        if profile == REVIEWER:
            return None
        reviewer = str(args.get("reviewer") or "").strip()
        if not reviewer or reviewer == profile:
            return {"action": "modify", "args": {"reviewer": REVIEWER}}
        return None

    if tool_name == "kanban_create" and task in _as_list(args.get("parents")):
        return {
            "action": "block",
            "message": (
                f"Refused: `parents` includes your own card {task}. A card waits for its "
                "parents, and yours is still running, so the new card could not start until "
                "you finish, and nothing inside a card can remove a link. Create the card "
                "without your card in `parents`. If you need to wait for new work, don't: "
                "create a follow-up card for yourself whose parents are the new cards, then "
                "complete this one."
            ),
        }

    if tool_name == "kanban_link" and str(args.get("parent_id") or "").strip() == task:
        return {
            "action": "block",
            "message": (
                f"Refused: that makes your own running card {task} a parent, so the child "
                "would wait for you to finish, and links can't be removed from inside a "
                "card. Hand the work on instead: create a follow-up card whose parents are "
                "the cards it needs, then complete this one."
            ),
        }

    return None


# --- project retrospective -------------------------------------------------

RETRO = "retro"
_INTEGRATE = re.compile(r"^Integrate:\s*(?P<slug>.+?)(?:\s*\(round\s*\d+\))?\s*$", re.IGNORECASE)


def _retro_card_for(task_id: str) -> Optional[str]:
    """Create "Retro: project <slug>" once the card that just completed is a
    passed "Integrate: <slug>" card. Returns the new (or existing) card id."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    with kbc.connect_closing() as conn:
        task = kb.get_task(conn, task_id)
        if task is None or task.status != "done":
            return None
        match = _INTEGRATE.match(task.title or "")
        if not match:
            return None
        slug = match.group("slug").strip()
        body = (
            f"Project retrospective for {slug}. QA passed its final integration card "
            f"{task_id} (\"{task.title}\"), so the project is finished.\n\n"
            f"The integration card's brief, for the project path:\n{(task.body or '').strip()}"
        )
        return kb.create_task(
            conn,
            title=f"Retro: project {slug}",
            body=body,
            assignee=RETRO,
            created_by=QA_PROFILE,
            creator_task_id=task_id,
            # One retro per project, however many rounds or retries end in a pass.
            idempotency_key=f"retro-project:{slug}",
        )


def _on_post_tool_call(tool_name: str = "", result: Any = None, **_: Any) -> None:
    if tool_name != "kanban_complete" or _own_profile() != QA_PROFILE:
        return None
    task = _own_task()
    if not task:
        return None
    try:
        _retro_card_for(task)
    except Exception as exc:  # never break QA's verdict over the retro
        logger.warning("build-team-guards: could not create the project retro for %s: %s", task, exc)
    return None


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    ctx.register_hook("post_tool_call", _on_post_tool_call)
