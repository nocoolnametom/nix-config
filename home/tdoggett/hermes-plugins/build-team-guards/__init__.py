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

  completion needs proof
          proof-schema (B1) says what evidence each card type needs, but
          nothing enforced it: a card could complete with a summary alone.
          The clearest classes (code, deploy, integration) are now checked
          in pre_tool_call: kanban_complete is refused with the reason
          unless the summary or result names the evidence the class
          requires. Docs cards are a follow-up (rendered artifact) as are
          card types not in proof-schema.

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
          Any of them can carry "superseded": [...], cards this same triage
          created by mistake. The lead can't close those either, and one left
          on the board gets dispatched, gives up and starts another triage
          (2027-01-01). They are archived, unless work on them has started.

  metadata reaches the board
          kanban_complete's ``metadata`` is a bare object, and Hermes's schema
          sanitizer gives it ``properties: {}``; llama.cpp's grammar reads that
          as "no keys allowed", so every local-model completion arrived with
          ``metadata: {}`` and triage decisions were lost (2026-12-19). On
          load, the schema gets ``additionalProperties: true``, as upstream's
          kanban_request_review metadata already has.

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


# --- completion needs proof --------------------------------------------------
# proof-schema (B1) names the evidence each card type needs. We enforce the
# clearest classes here; the card type is read from the card's title, the way
# the team already names cards (Code / Deploy / Integration / Docs).

# Evidence markers the summary or result must name, per card-type class.
# Each class is a list of (human label, regex) alternatives; naming ANY of
# them counts as proof for that class. These are deliberately broad so a
# worker that ran the real check isn't falsely refused; they only catch
# "done with a summary alone". A class may additionally set `_ALL_OF` to a
# list of groups that must ALL appear (each group satisfied by naming any
# one of its alternatives) — used by integration, which needs both a test
# run across the parts and assembly notes, not just one or the other.
_TEST_RUN_MARKERS = [
    ("check-fast", r"check[- _]?fast"),
    ("check-eval", r"check[- _]?eval"),
    ("tests/run.sh", r"tests?/run\.sh"),
    ("make check", r"make\s+check"),
    ("a PASS line", r"\bPASS\b"),
]
_PROOF_CLASSES = {
    # Code: test/build output for the card's own check command.
    "code": [
        *_TEST_RUN_MARKERS,
        ("exit 0", r"exit(?:ed)?\s+(?:code\s+)?0\b"),
    ],
    # Deploy: a remote readback (ssh <host> ...) showing the desired state.
    "deploy": [
        ("an ssh readback", r"\bssh\s+\S+"),
        ("systemctl status/show", r"systemctl\s+(status|show)"),
        ("active (running)", r"\bactive\s*\(running\)"),
        ("the word 'readback'", r"readback"),
        ("journalctl", r"journ(a|al)l"),
    ],
    # Integration: a full test run across parts PLUS assembly notes.
    "integration": {
        "any_of": [
            *_TEST_RUN_MARKERS,
            ("assembly notes", r"assembly"),
        ],
        "all_of": [
            # At least one of the full-test-run markers ...
            _TEST_RUN_MARKERS,
            # ... and the assembly notes.
            [("assembly notes", r"assembly")],
        ],
    },
}


def _matches_any(patterns: list[tuple[str, str]], text: str) -> bool:
    return any(re.search(pattern, text, re.IGNORECASE) for _label, pattern in patterns)

# Which proof-schema class a card belongs to is keyed off its title (see
# _card_class below). A card that matches none is NOT refused: docs is a
# follow-up (rendered artifact), and card types proof-schema doesn't cover
# stay unrefused rather than guessed at.


def _card_class(title: str) -> str:
    """Return the proof-schema class for a card title, or '' if unknown."""
    head = title.split(":", 1)[0].strip().lower() if title else ""
    if head.startswith("code"):
        return "code"
    if head.startswith("deploy"):
        return "deploy"
    if head.startswith("integration") or head.startswith("integrate"):
        return "integration"
    # Docs is a follow-up (rendered artifact); don't refuse it yet.
    return ""


def _task_title(task_id: str) -> str:
    """Read the card's title from the board, empty on any failure."""
    try:
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc

        with kbc.connect_closing() as conn:
            task = kb.get_task(conn, task_id)
            return (task.title or "") if task else ""
    except Exception:
        return ""


def _class_spec(cls: str) -> tuple[list[tuple[str, str]], list[list[tuple[str, str]]]]:
    """Return (any_of, all_of) for a class: matching any one any_of marker
    counts, and every all_of group must also be matched by at least one of its
    own markers."""
    spec = _PROOF_CLASSES.get(cls)
    if isinstance(spec, dict):
        return spec["any_of"], spec.get("all_of", [])
    return (spec or []), []


def required_proof(title: str) -> str:
    """Human-readable proof requirement for a card title, '' if not enforced."""
    cls = _card_class(title)
    if not cls:
        return ""
    any_of, all_of = _class_spec(cls)
    parts = [f"proof-schema class '{cls}' -> name at least one of: "
             + ", ".join(f"{label!r}" for label, _ in any_of)]
    if len(all_of) > 1:
        # More than one required group: say so explicitly, because a summary
        # that names just one marker (enough for the any_of half) is refused
        # and the worker must supply every group.
        parts.append(
            "AND name at least one from each of these groups: "
            + "; ".join(
                " ".join(f"({label!r})" for label, _ in group)
                for group in all_of
            )
            + ". Naming only one marker total is not enough — supply both "
            "kinds of evidence."
        )
    return " ".join(parts) + " Quote the real command output or readback, not just the fact it ran."


def _has_proof(text: str, cls: str) -> bool:
    """True if the completion text names evidence for class `cls`: any one of
    the class's any_of markers, plus every all_of group matched."""
    if not text:
        return False
    any_of, all_of = _class_spec(cls)
    if not _matches_any(any_of, text):
        return False
    return all(_matches_any(group, text) for group in all_of)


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

    if tool_name == "kanban_complete":
        title = _task_title(task)
        required = required_proof(title)
        if required:
            text = " ".join(str(args.get(key) or "") for key in ("summary", "result")).strip()
            if not _has_proof(text, _card_class(title)):
                return {
                    "action": "block",
                    "message": (
                        f"Refused: your completion of {task} names no proof. The proof-schema "
                        "class for this card type requires: "
                        + required
                        + " Quote the real output (or the readback) in the summary or result "
                        "and try again."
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


def _archive_superseded(kb: Any, conn: Any, triage_id: str, decision: dict[str, Any]) -> None:
    """Archive the cards the lead says it created by mistake. Only cards this
    triage created, that nobody is working on and that aren't its replacements."""
    keep = set(_as_list(decision.get("cards")))
    for card in dict.fromkeys(filter(None, _as_list(decision.get("superseded")))):
        task = kb.get_task(conn, card)
        created = next((e.payload or {} for e in kb.list_events(conn, card) if e.kind == "created"), {}) \
            if task else {}
        if created.get("creator_task_id") != triage_id:
            reason = "this triage did not create it"
        elif card in keep:
            reason = "it is also listed as a replacement"
        elif task.status in ("running", "review", "done", "archived"):
            reason = f"it is {task.status}"
        else:
            kb.add_comment(conn, card, f"{LEAD} (triage {triage_id})",
                           f"Created by mistake; archived after triage {triage_id}.")
            kb.archive_task(conn, card)
            logger.info("build-team-guards: triage %s: archived superseded %s", triage_id, card)
            continue
        logger.warning("build-team-guards: triage %s: superseded %s left alone: %s", triage_id, card, reason)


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
        # First, and on its own: the stuck card may already be closed, and a
        # problem here must not lose the decision about it.
        try:
            _archive_superseded(kb, conn, triage_id, decision)
        except Exception as exc:
            logger.warning("build-team-guards: triage %s: superseded cards: %s", triage_id, exc)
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


def _free_form_complete_metadata() -> bool:
    """Mark kanban_complete's ``metadata`` free-form, in place.

    The registry keeps the schema dict it was given, so changing the module's
    constant changes what every later request sends. Returns whether the
    schema now allows extra keys."""
    try:
        from tools.kanban_tools_schemas import KANBAN_COMPLETE_SCHEMA
    except Exception as exc:  # not running inside Hermes (tests, old builds)
        logger.debug("build-team-guards: kanban schemas unavailable: %s", exc)
        return False
    meta = KANBAN_COMPLETE_SCHEMA.get("parameters", {}).get("properties", {}).get("metadata")
    if not isinstance(meta, dict) or meta.get("type") != "object":
        logger.warning("build-team-guards: kanban_complete metadata schema changed; not patched")
        return False
    meta.setdefault("additionalProperties", True)
    return meta.get("additionalProperties") is True


def register(ctx) -> None:
    _free_form_complete_metadata()
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    ctx.register_hook("post_tool_call", _on_post_tool_call)
