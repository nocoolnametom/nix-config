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

  triage decisions take effect
          A card that gives up becomes a "Triage: <title>" card for the lead
          (build-team-supervisor, in the dispatcher). The lead decides, but a
          task worker can't unblock, retime or complete another card, so it
          completes the triage card with metadata
          {"triage": {"action": ...}} and this plugin carries it out:
            retry    {"max_runtime_seconds": n, "note": ...}: new limit
                     (capped by config.json's max_runtime_cap_seconds),
                     the note as a comment, then unblock
            replace  {"cards": [...], "note": ...}: the stuck card's
                     children also wait on the new cards, then it is
                     completed as superseded
            human    {"question": ...}: comment on the stuck card, ntfy the
                     human; the card stays blocked

The rules only apply inside a dispatched card (HERMES_KANBAN_TASK set); a
human driving a profile from the CLI is not affected.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.request
from pathlib import Path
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


# --- triage decisions ------------------------------------------------------

LEAD = "lead"
_TRIAGE_KEY = re.compile(r"^triage:(?P<task>[A-Za-z0-9_.-]+):\d+$")


def _config() -> dict[str, Any]:
    try:
        return json.loads((Path(__file__).parent / "config.json").read_text())
    except (OSError, ValueError):
        return {}


def _notify(title: str, message: str) -> None:
    server = (os.environ.get("NTFY_SERVER_URL") or "").rstrip("/")
    topic = os.environ.get("NTFY_TOPIC") or ""
    if not server or not topic:
        logger.info("build-team-guards: no ntfy configured; would have sent: %s", title)
        return
    req = urllib.request.Request(f"{server}/{topic}", data=message.encode(), method="POST")
    req.add_header("Title", title)
    req.add_header("Priority", "urgent")
    req.add_header("Tags", "construction")
    token = os.environ.get("NTFY_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        urllib.request.urlopen(req, timeout=15).close()
    except Exception as exc:
        logger.warning("build-team-guards: ntfy failed: %s", exc)


def _apply_triage(triage_id: str, decision: dict[str, Any]) -> str:
    """Carry out the lead's decision on the card a Triage card is about. The
    lead's own tools can't: a task worker may not unblock, retime or complete
    another card. Returns what was done, for the log."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    with kbc.connect_closing() as conn:
        triage = kb.get_task(conn, triage_id)
        match = _TRIAGE_KEY.match((triage.idempotency_key or "") if triage else "")
        if not match:
            return "not a supervisor triage card"
        stuck_id = match.group("task")
        stuck = kb.get_task(conn, stuck_id)
        if stuck is None or stuck.status != "blocked":
            return f"{stuck_id} is no longer blocked; nothing to do"
        action = str(decision.get("action") or "").strip().lower()
        note = str(decision.get("note") or "").strip()
        author = f"{LEAD} (triage {triage_id})"

        if action == "retry":
            cap = int(_config().get("max_runtime_cap_seconds", 4 * 5400))
            wanted = decision.get("max_runtime_seconds")
            if wanted is not None:
                runtime = max(60, min(int(wanted), cap))
                with kbc.write_txn(conn):
                    conn.execute("UPDATE tasks SET max_runtime_seconds = ? WHERE id = ?",
                                 (runtime, stuck_id))
            kb.add_comment(conn, stuck_id, author,
                           "Retried after triage"
                           + (f" with a {runtime} s limit" if wanted is not None else "")
                           + (f". {note}" if note else "."))
            kb.unblock_task(conn, stuck_id)
            return f"retried {stuck_id}"

        if action == "replace":
            cards = [str(c).strip() for c in (decision.get("cards") or []) if str(c).strip()]
            missing = [c for c in cards if kb.get_task(conn, c) is None]
            if not cards or missing or stuck_id in cards:
                return f"replace refused: cards {cards}, missing {missing}"
            # Whatever waited on the stuck card now waits on its replacements.
            for child in kb.child_ids(conn, stuck_id):
                for card in cards:
                    kb.link_tasks(conn, parent_id=card, child_id=child)
            kb.complete_task(
                conn, stuck_id, force=True,
                result=f"Superseded after triage {triage_id} by {', '.join(cards)}."
                + (f" {note}" if note else ""),
            )
            return f"replaced {stuck_id} with {cards}"

        if action == "human":
            question = str(decision.get("question") or note or "see the triage card").strip()
            kb.add_comment(conn, stuck_id, author, f"Needs the human: {question}")
            _notify(f"Build team: {stuck_id} needs you",
                    f'"{stuck.title}" is stuck and the lead can\'t resolve it: {question}\n'
                    f"hermes kanban show {stuck_id}")
            return f"handed {stuck_id} to the human"

        return f"unknown triage action {action!r}"


def _on_post_tool_call(tool_name: str = "", args: Any = None, result: Any = None, **_: Any) -> None:
    if tool_name != "kanban_complete":
        return None
    task = _own_task()
    if not task:
        return None
    profile = _own_profile()
    if profile == QA_PROFILE:
        try:
            _retro_card_for(task)
        except Exception as exc:  # never break QA's verdict over the retro
            logger.warning("build-team-guards: could not create the project retro for %s: %s", task, exc)
    elif profile == LEAD:
        metadata = (args or {}).get("metadata") if isinstance(args, dict) else None
        decision = metadata.get("triage") if isinstance(metadata, dict) else None
        if isinstance(decision, dict):
            try:
                logger.info("build-team-guards: triage %s: %s", task, _apply_triage(task, decision))
            except Exception as exc:
                logger.warning("build-team-guards: could not apply triage %s: %s", task, exc)
    return None


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    ctx.register_hook("post_tool_call", _on_post_tool_call)
