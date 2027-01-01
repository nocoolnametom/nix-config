"""build-team-supervisor: recovery the build team's cards can't do for themselves.

Loaded by the main profile, whose gateway runs the Kanban dispatcher
(home/tdoggett/common/optional/services/hermes-build-team.nix). It answers
two failures from the manga-placement project (2026-12-04), where a builder
card ran a 7,000-file copy that outlasted its 90-minute limit:

  no leftovers
          The roles run their shells over SSH as the agent-worker user. The
          dispatcher's time limit kills the agent, but not what it started on
          the other end of that SSH connection, so the copy ran on. The retry
          found the job half done, started it again, and two copies ran side
          by side. Each process a card starts carries the card's id
          (HERMES_KANBAN_TASK, forwarded by the SSH backend and accepted by
          sshd; see agent-worker.nix), and `agent-worker-reap` stops them by
          that id. They are stopped right before a card is (re)spawned, at
          once when the tick reports a card timed out, crashed or stale, and
          by a periodic sweep for any card that no longer has a live agent.
          The same sweep stops the agent itself when its run has ended but
          it hasn't (a card blocked mid-turn kept its agent working beside
          its replacement for 1.5 hours, 2026-12-05).

  a stuck card goes to the lead
          After its retries the card was blocked, and nothing on the board
          reacts to that: the lead only runs on cards of its own. Now a card
          that gives up becomes a "Triage: <title>" card for the lead, which
          decides (retry with a longer limit, split into new cards, or ask
          the human; build-team-guards applies the decision), and the human
          gets an ntfy message either way. A card whose triage has already
          failed `max_triage_rounds` times, or a Triage card that itself gives
          up, goes to the human only.

  branch names git accepts
          Hermes names a card's branch after its title, cut to 40 characters,
          so a title with a version number can end in "." ("...-to-v1.1."),
          which git refuses. Every retry builds the same name, so the card
          could never start (2027-01-01; upstream v1.1.2 still does it). The
          name is corrected as the dispatcher sets up the card's worktree.

Settings come from config.json beside this file, written by Nix. ntfy uses the
gateway's own NTFY_SERVER_URL, NTFY_TOPIC and NTFY_TOKEN. Nothing here may
break dispatching: every failure is logged and swallowed.
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

_DEFAULTS = {
    "ssh": "ssh",
    "ssh_key": "",
    "worker_user": "agent-worker",
    "worker_host": "127.0.0.1",
    "reap_command": "agent-worker-reap",
    "lead_profile": "lead",
    "triage_runtime_seconds": 5400,
    "max_triage_rounds": 2,
    "sweep_interval_seconds": 60,
}

TRIAGE_PREFIX = "Triage:"
CREATED_BY = "supervisor"
# Dispatcher outcomes after which a card has no agent but may have leftovers.
_TROUBLE_FIELDS = (
    "timed_out", "crashed", "stale", "auto_blocked", "reaped_terminal_workers", "reconciled_orphans",
)

_config: Optional[dict[str, Any]] = None
_sweep_lock = threading.Lock()
_last_sweep = 0.0


def _cfg() -> dict[str, Any]:
    global _config
    if _config is None:
        cfg = dict(_DEFAULTS)
        try:
            cfg.update(json.loads((Path(__file__).parent / "config.json").read_text()))
        except (OSError, ValueError) as exc:
            logger.warning("build-team-supervisor: no usable config.json, using defaults: %s", exc)
        _config = cfg
    return _config


# --- the worker side --------------------------------------------------------

def _reap(*args: str) -> Optional[str]:
    """Run agent-worker-reap as the worker. Returns its stdout, None on failure."""
    cfg = _cfg()
    cmd = [cfg["ssh"], "-F", "/dev/null", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
           "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=accept-new"]
    if cfg["ssh_key"]:
        cmd += ["-i", cfg["ssh_key"]]
    cmd += [f"{cfg['worker_user']}@{cfg['worker_host']}", cfg["reap_command"], *args]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("build-team-supervisor: %s %s failed: %s", cfg["reap_command"], " ".join(args), exc)
        return None
    if out.returncode != 0:
        logger.warning("build-team-supervisor: %s %s exited %s: %s",
                       cfg["reap_command"], " ".join(args), out.returncode, out.stderr.strip()[:300])
        return None
    return out.stdout


def _reap_tasks(task_ids: Iterable[str]) -> None:
    ids = sorted({t for t in task_ids if t})
    if not ids:
        return
    out = _reap(*ids)
    if out and out.strip():
        logger.info("build-team-supervisor: %s", out.strip().replace("\n", "; "))


def _has_live_agent(task: Any) -> bool:
    pid = getattr(task, "worker_pid", None)
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, OSError):
        return True  # exists, or we can't tell: leave it alone
    return True


# --- the agent side -----------------------------------------------------------

_AGENT_GRACE_SECONDS = 60       # after a run ends, Hermes's own shutdown goes first
_AGENT_KILL_AFTER_SECONDS = 30  # TERM, then KILL if it is still there
_AGENT_LOOKBACK_SECONDS = 2 * 86400
_agents_termed: dict[int, float] = {}


def _is_managed_worker(pid: int) -> bool:
    try:
        return b"agent.managed_worker" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False


def _stop_orphaned_agents(conn: Any) -> list[str]:
    """Stop agents whose run has ended. Returns the cards they belonged to.

    Hermes runs a card's agent in its own `agent.managed_worker` process and
    records it in a `worker_bound` event (pid plus a start-time fingerprint).
    The agent watches its run's worker_pid and exits when that process dies,
    but ending a run clears worker_pid, and the watcher skips a cleared pid:
    a card blocked while its agent was mid-turn (t_fd3299af, 2026-12-05) left
    the agent working for 1.5 hours beside the card's replacement.
    """
    from hermes_cli.kanban_db_dispatch import _worker_alive

    now = time.time()
    rows = conn.execute(
        "SELECT e.task_id, e.payload, r.status, r.ended_at FROM task_events e "
        "JOIN task_runs r ON r.id = e.run_id "
        "WHERE e.kind = 'worker_bound' AND e.created_at > ?",
        (int(now - _AGENT_LOOKBACK_SECONDS),),
    ).fetchall()
    live: set[int] = set()  # bound to a run that is still going: never touch
    ended: dict[int, tuple[str, str]] = {}
    for task_id, payload, status, ended_at in rows:
        try:
            bound = json.loads(payload)
            pid = int(bound["pid"])
        except (TypeError, ValueError, KeyError):
            continue
        if status == "running" or ended_at is None:
            live.add(pid)
        elif now - ended_at >= _AGENT_GRACE_SECONDS:
            ended[pid] = (task_id, str(bound.get("started_at") or ""))

    stopped = []
    for pid, (task_id, fingerprint) in ended.items():
        # The fingerprint guards against a recycled pid; an unverified one is
        # never signalled, as Hermes's own reclaim does.
        if (pid in live or not fingerprint or fingerprint == "unverified"
                or not _worker_alive(pid, fingerprint) or not _is_managed_worker(pid)):
            _agents_termed.pop(pid, None)
            continue
        first = _agents_termed.setdefault(pid, now)
        sig = signal.SIGKILL if now - first >= _AGENT_KILL_AFTER_SECONDS else signal.SIGTERM
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            continue
        except OSError as exc:
            logger.warning("build-team-supervisor: could not stop agent %s of %s: %s", pid, task_id, exc)
            continue
        logger.info("build-team-supervisor: stopped agent %s of %s (run ended; %s)",
                    pid, task_id, signal.Signals(sig).name)
        stopped.append(task_id)
    return stopped


def _sweep(board: Optional[str]) -> None:
    """Stop agents whose run has ended, then tagged processes whose card has no live agent."""
    if not _sweep_lock.acquire(blocking=False):
        return
    try:
        from hermes_cli import kanban_db_connect as kbc

        try:
            with kbc.connect_closing(board=board) as conn:
                _stop_orphaned_agents(conn)
        except Exception as exc:
            logger.warning("build-team-supervisor: agent sweep failed: %s", exc)
        out = _reap("--list")
        if not out:
            return
        tagged = {line.split()[0] for line in out.splitlines() if line.strip()}
        if not tagged:
            return
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc

        orphaned = []
        with kbc.connect_closing(board=board) as conn:
            for task_id in tagged:
                task = kb.get_task(conn, task_id)
                if task is None or not _has_live_agent(task):
                    orphaned.append(task_id)
        _reap_tasks(orphaned)
    except Exception as exc:
        logger.warning("build-team-supervisor: sweep failed: %s", exc)
    finally:
        _sweep_lock.release()


# --- telling the lead and the human -----------------------------------------

def _notify(title: str, message: str, priority: str = "high") -> None:
    server = (os.environ.get("NTFY_SERVER_URL") or "").rstrip("/")
    topic = os.environ.get("NTFY_TOPIC") or ""
    if not server or not topic:
        logger.info("build-team-supervisor: no ntfy configured; would have sent: %s", title)
        return

    def send() -> None:
        req = urllib.request.Request(f"{server}/{topic}", data=message.encode(), method="POST")
        req.add_header("Title", title)
        req.add_header("Priority", priority)
        req.add_header("Tags", "construction")
        token = os.environ.get("NTFY_TOKEN")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            urllib.request.urlopen(req, timeout=15).close()
        except Exception as exc:
            logger.warning("build-team-supervisor: ntfy failed: %s", exc)

    threading.Thread(target=send, name="build-team-supervisor-ntfy", daemon=True).start()


def _runs_text(kb: Any, conn: Any, task_id: str) -> str:
    lines = []
    for run in kb.list_runs(conn, task_id)[-5:]:
        length = (run.ended_at - run.started_at) if run.ended_at else None
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(run.started_at))
        lines.append(
            f"- run {run.id} ({run.profile or '?'}), started {when}"
            + (f", {length // 60} min" if length is not None else "")
            + f": {run.outcome or run.status}"
            + (f" - {run.error.strip()[:200]}" if run.error else "")
        )
    return "\n".join(lines) or "- (no runs recorded)"


def _triage_body(kb: Any, conn: Any, task: Any) -> str:
    children = kb.child_ids(conn, task.id)
    return f"""Card {task.id} ("{task.title}", assignee {task.assignee or '-'}) gave up after its \
retries and is blocked. Nothing on the board moves past it until it is resolved: \
cards waiting on it: {', '.join(children) or 'none'}.

Time limit: {task.max_runtime_seconds or 'none'} s. Last error: {(task.last_failure_error or '-').strip()[:300]}

Recent runs:
{_runs_text(kb, conn, task.id)}

Any processes those runs left on the worker have been stopped, so what you see in \
the project files is all that is left of them.

The stuck card's brief:
{(task.body or '').strip()[:4000]}"""


def _escalate(board: Optional[str], task_ids: Iterable[str]) -> None:
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    cfg = _cfg()
    with kbc.connect_closing(board=board) as conn:
        for task_id in sorted(set(task_ids)):
            task = kb.get_task(conn, task_id)
            if task is None or task.status != "blocked":
                continue
            if (task.title or "").startswith(TRIAGE_PREFIX):
                _notify(f"Build team: triage gave up ({task_id})",
                        f'"{task.title}" could not finish. The card it was triaging needs you: '
                        f"hermes kanban show {task_id}", priority="urgent")
                continue
            rounds = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE idempotency_key LIKE ?", (f"triage:{task_id}:%",),
            ).fetchone()[0]
            if rounds >= int(cfg["max_triage_rounds"]):
                _notify(f"Build team: card stuck again ({task_id})",
                        f'"{task.title}" gave up again after {rounds} triage round(s). It needs you: '
                        f"hermes kanban show {task_id}", priority="urgent")
                continue
            episode = len(kb.list_runs(conn, task_id))
            triage_id = kb.create_task(
                conn,
                title=f"{TRIAGE_PREFIX} {task.title}",
                body=_triage_body(kb, conn, task),
                assignee=cfg["lead_profile"],
                created_by=CREATED_BY,
                max_runtime_seconds=int(cfg["triage_runtime_seconds"]),
                idempotency_key=f"triage:{task_id}:{episode}",
            )
            _notify(f"Build team: card gave up ({task_id})",
                    f'"{task.title}" gave up after its retries. The lead is triaging it on {triage_id}.')


# --- branch names -----------------------------------------------------------

def _valid_branch(name: str) -> str:
    """``name`` without the dots git refuses; other names come back unchanged."""
    fixed = re.sub(r"\.{2,}", ".", name)
    while fixed.endswith((".", ".lock")):
        fixed = fixed.removesuffix(".lock").rstrip(".-")
    return fixed


def _fix_branch_names() -> bool:
    """Correct a card's branch name before its worktree is made. The dispatcher
    saves the name this returns on the card. Returns whether it is in place."""
    try:
        from hermes_cli import kanban_db_workspace as kbw
        resolve = kbw._resolve_worktree_workspace
    except Exception as exc:
        logger.warning("build-team-supervisor: branch names not corrected: %s", exc)
        return False
    if getattr(resolve, "_fixes_branch_names", False):
        return True

    def fixed(task: Any, *args: Any, **kwargs: Any) -> Any:
        name = (task.branch_name or "").strip()
        if name and _valid_branch(name) != name:
            task.branch_name = _valid_branch(name)
            logger.info("build-team-supervisor: %s: branch %r is now %r", task.id, name, task.branch_name)
        return resolve(task, *args, **kwargs)

    fixed._fixes_branch_names = True
    kbw._resolve_worktree_workspace = fixed
    return True


# --- hooks ------------------------------------------------------------------

def _on_task_claimed(task_id: str = "", **_: Any) -> None:
    # Right before the dispatcher spawns an agent for the card: nothing tagged
    # with it can be legitimate yet, and a leftover would race the new agent.
    try:
        _reap_tasks([task_id])
    except Exception as exc:
        logger.warning("build-team-supervisor: reap before %s failed: %s", task_id, exc)


def _on_dispatch_tick(board: Optional[str] = None, dry_run: bool = False,
                      result: Any = None, **_: Any) -> None:
    global _last_sweep
    if dry_run or result is None:
        return
    troubled: set[str] = set()
    for field in _TROUBLE_FIELDS:
        troubled.update(str(t) for t in (getattr(result, field, None) or []))
    try:
        if troubled:
            _reap_tasks(troubled)
            _escalate(board, troubled)
    except Exception as exc:
        logger.warning("build-team-supervisor: handling %s failed: %s", sorted(troubled), exc)
    now = time.monotonic()
    if now - _last_sweep >= float(_cfg()["sweep_interval_seconds"]):
        _last_sweep = now
        threading.Thread(target=_sweep, args=(board,), name="build-team-supervisor-sweep",
                         daemon=True).start()


def register(ctx) -> None:
    _fix_branch_names()
    ctx.register_hook("kanban_task_claimed", _on_task_claimed)
    ctx.register_hook("on_kanban_dispatch_tick", _on_dispatch_tick)
