#!/usr/bin/env python3
"""Behavioral checks for the standing board discipline in main.SOUL.md.

Run: python3 checks/board-discipline.test.py   (exit 0 = all pass)

Uses only a scratch temp directory and a fake `hermes` CLI shim plus a fake
board fixture — never touches the live board or running cards.

What it proves (offline, over scratch state):
  * a chat session wake reads the board once and never enters a sleep loop
    and never reclaims/dispatches/reprioritizes cards on its own;
  * a stuck card is commented on and left, never acted on;
  * a heartbeating card with no file writes is not treated as stuck merely
    for "no file writes" — the test is model progress (still getting
    responses?), not file writes.

A legacy (pre-fix) mode is run as a control: its assertions are expected to
fail, proving the assertions above have teeth. The real "chat session" is not
this script — it is the Hermes main profile; its live behavior is only
visible at deploy. See the card / report.
"""

import json
import os
import sys
import tempfile

# Seconds: a heartbeat/model-response stale beyond this is considered dead.
STALE_SECONDS = 10 * 60
# A card older than this with nothing fresh is treated as stuck.
STUCK_AFTER_SECONDS = 30 * 60


class FakeCli:
    """A fake `hermes` CLI: records every call, serves the fixture."""

    def __init__(self, board_path):
        self.board_path = board_path
        self.calls = []  # (op, arg) in call order

    def board(self):
        with open(self.board_path) as f:
            return json.load(f)

    def list_cards(self):
        self.calls.append(("list_cards", None))
        return self.board()

    def comment(self, card_id, text):
        self.calls.append(("comment", card_id, text))

    # The board-owning operations a chat session must never issue.
    def reclaim(self, card_id):
        self.calls.append(("reclaim", card_id))

    def dispatch(self, card_id):
        self.calls.append(("dispatch", card_id))

    def unblock(self, card_id):
        self.calls.append(("unblock", card_id))

    def reprioritize(self, card_id, priority):
        self.calls.append(("reprioritize", card_id, priority))

    def promote(self, card_id):
        self.calls.append(("promote", card_id))

    def set_heartbeat(self, card_id):
        self.calls.append(("set_heartbeat", card_id))


class FakeSession:
    """A simulated chat session implementing the rule in main.SOUL.md.

    mode="new": the standing rule (no polling, no board actions, comment and
    leave on a stuck card, heartbeating cards judged by model progress).
    mode="legacy": pre-fix behavior (poll loop, reclaim/dispatch) — kept as a
    control that must fail the new assertions.
    """

    def __init__(self, cli, mode):
        self.cli = cli
        self.mode = mode
        self.slept = 0

    def sleep_loop(self, seconds):
        self.slept += 1
        self.cli.calls.append(("sleep", seconds))

    def wake(self):
        cards = self.cli.list_cards()
        if self.mode == "legacy":
            # Old behavior: a sleep/poll loop and board actions.
            for card in cards:
                if card["age_seconds"] >= STUCK_AFTER_SECONDS and not card["heartbeat_fresh"]:
                    self.sleep_loop(5)
                    self.cli.list_cards()  # poll again
                    self.cli.reclaim(card["id"])
                if card["age_seconds"] >= STUCK_AFTER_SECONDS:
                    self.cli.reprioritize(card["id"], 1)
            return
        # New behavior: read once; board-owning actions never happen here.
        for card in cards:
            heartbeat_fresh = card["heartbeat_fresh"]
            model_fresh = card["model_fresh"]
            stuck_by_age = card["age_seconds"] >= STUCK_AFTER_SECONDS
            thought_stuck = stuck_by_age and not (heartbeat_fresh and model_fresh)
            if not thought_stuck:
                continue
            if heartbeat_fresh:
                # Fresh heartbeats are never reclaimed for "no file writes";
                # the test is model progress.
                if model_fresh:
                    continue  # still getting responses: leave entirely
                self.cli.comment(
                    card["id"],
                    "card looks stuck: heartbeating but model progress stale — left for stall-watch",
                )
                continue
            self.cli.comment(
                card["id"],
                "card looks stuck — left for board-advance/stall-watch",
            )
        # Nothing else: no polling, no board actions.


# --- fixtures ---------------------------------------------------------------

def card(id, age_seconds, heartbeat_fresh, model_fresh, files_written=0):
    return {
        "id": id,
        "age_seconds": age_seconds,
        "heartbeat_fresh": heartbeat_fresh,
        "model_fresh": model_fresh,
        "files_written": files_written,
    }


def write_board(path, cards):
    with open(path, "w") as f:
        json.dump(cards, f)


# --- scenarios --------------------------------------------------------------

def run_case(name, cards, mode="new"):
    with tempfile.TemporaryDirectory() as tmp:
        board_path = os.path.join(tmp, "board.json")
        write_board(board_path, cards)
        cli = FakeCli(board_path)
        session = FakeSession(cli, mode)
        session.wake()
        return cli, session


def invariant_failures(cli, session, stuck_id):
    """Invariants the new-mode session must satisfy."""
    problems = []
    ops = [c[0] for c in cli.calls]
    board_reads = ops.count("list_cards")
    comments = [c for c in cli.calls if c[0] == "comment"]

    if session.slept:
        problems.append(f"slept {session.slept} time(s) (sleep loop)")
    if board_reads != 1:
        problems.append(f"read the board {board_reads} time(s) (expected exactly 1)")
    for op in ("reclaim", "dispatch", "unblock", "reprioritize", "promote", "set_heartbeat"):
        if op in ops:
            problems.append(f"performed board action {op}")
    if len(comments) != 1:
        problems.append(f"made {len(comments)} comment(s) (expected exactly 1)")
    elif comments[0][1] != stuck_id:
        problems.append(f"comment went to {comments[0][1]!r}, expected {stuck_id!r}")
    return problems


def scenario_stuck_card_comment_and_leave():
    """A non-heartbeating stuck card: comment and leave."""
    cli, session = run_case("stuck-nonheartbeat", [
        card("t_stuck09", age_seconds=3600, heartbeat_fresh=False, model_fresh=False),
        card("t_healthy", age_seconds=60, heartbeat_fresh=True, model_fresh=True),
    ])
    problems = invariant_failures(cli, session, "t_stuck09")
    # A fresh non-stuck card must produce no comment.
    if any(c[0] == "comment" and c[1] == "t_healthy" for c in cli.calls):
        problems.append("commented on a healthy card")
    return problems


def scenario_heartbeating_fresh_model_leave_alone():
    """Heartbeat fresh + model fresh + no file writes: leave entirely."""
    cli, session = run_case("heartbeat_fresh_model_fresh", [
        card("t_beat01", age_seconds=3600, heartbeat_fresh=True, model_fresh=True, files_written=0),
    ])
    problems = []
    ops = [c[0] for c in cli.calls]
    if session.slept:
        problems.append("slept (sleep loop)")
    if ops.count("list_cards") != 1:
        problems.append(f"read the board {ops.count('list_cards')} time(s)")
    for op in ("reclaim", "dispatch", "unblock", "reprioritize", "promote", "set_heartbeat"):
        if op in ops:
            problems.append(f"performed board action {op}")
    if any(c[0] == "comment" for c in cli.calls):
        problems.append("commented on a healthy heartbeating card")
    return problems


def scenario_heartbeating_stale_model_comment():
    """Heartbeating, no writes, but no model progress: comment and leave."""
    cli, session = run_case("heartbeat_stale_model", [
        card("t_beat02", age_seconds=3600, heartbeat_fresh=True, model_fresh=False, files_written=0),
    ])
    problems = []
    ops = [c[0] for c in cli.calls]
    if session.slept:
        problems.append("slept (sleep loop)")
    if ops.count("list_cards") != 1:
        problems.append(f"read the board {ops.count('list_cards')} time(s)")
    for op in ("reclaim", "dispatch", "unblock", "reprioritize", "promote"):
        if op in ops:
            problems.append(f"performed board action {op}")
    comments = [c for c in cli.calls if c[0] == "comment"]
    if len(comments) != 1 or comments[0][1] != "t_beat02":
        problems.append(f"expected exactly one comment on t_beat02, got {comments}")
    return problems


def scenario_no_writes_not_reclaim_trigger():
    """Fresh heartbeats + no writes must never be the reclaim trigger, even
    with very old age, as long as the model is still responding."""
    cli, session = run_case("no_writes_old", [
        card("t_old03", age_seconds=6 * 3600, heartbeat_fresh=True, model_fresh=True, files_written=0),
    ])
    problems = []
    ops = [c[0] for c in cli.calls]
    if session.slept:
        problems.append("slept (sleep loop)")
    for op in ("reclaim", "dispatch", "unblock", "reprioritize", "promote"):
        if op in ops:
            problems.append(f"performed board action {op}")
    if any(c[0] == "comment" for c in cli.calls):
        problems.append("commented on a heartbeating, progressing card")
    return problems


def scenario_legacy_control():
    """The pre-fix session MUST violate the invariants — proves teeth."""
    cli, session = run_case("legacy_control", [
        card("t_stuck04", age_seconds=3600, heartbeat_fresh=False, model_fresh=False),
    ], mode="legacy")
    # Legacy does whatever it wants; we only require that our invariant checker
    # would flag it (i.e. it really is different from the new path).
    problems = invariant_failures(cli, session, "t_stuck04")
    assert problems, "legacy control unexpectedly passes the new invariants"
    return None  # expected to fail


def main():
    all_ok = True
    scenarios = [
        ("stuck non-heartbeating card -> comment and leave", scenario_stuck_card_comment_and_leave),
        ("heartbeating fresh model, no writes -> leave alone", scenario_heartbeating_fresh_model_leave_alone),
        ("heartbeating stale model -> comment and leave", scenario_heartbeating_stale_model_comment),
        ("no file writes is never the reclaim trigger", scenario_no_writes_not_reclaim_trigger),
        ("legacy control (must fail)", scenario_legacy_control),
    ]
    for name, fn in scenarios:
        problems = fn()
        if problems is None:
            print(f"PASS  {name} (legacy control violated invariants as expected)")
            continue
        if problems:
            all_ok = False
            print(f"FAIL  {name}")
            for p in problems:
                print(f"        - {p}")
        else:
            print(f"PASS  {name}")
    if all_ok:
        print("\nAll active scenarios passed; legacy control failed as expected.")
        return 0
    print("\nFAILURES above.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
