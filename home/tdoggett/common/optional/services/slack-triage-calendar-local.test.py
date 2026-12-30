"""Offline tests for slack-triage-calendar-local.jq, the rules that turn
calendar events into do-not-speak blocks when services.slack-triage reads the
calendar locally. Feeds it events shaped like the Swift reader's output; needs
only `jq` on PATH. The Swift reader itself needs macOS and is not tested here.

Run:
  python3 -I home/tdoggett/common/optional/services/slack-triage-calendar-local.test.py
"""
import json
import os
import subprocess

RULES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "slack-triage-calendar-local.jq")


def event(title, others=3, **more):
    return {"title": title, "start": "2026-12-30T10:00:00-05:00", "end": "2026-12-30T10:30:00-05:00",
            "all_day": False, "cancelled": False, "declined": False, "others": others, **more}


def classify(events, owner="Pat", dni=("customer",)):
    out = subprocess.run(
        ["jq", "-c", "--arg", "owner", owner, "--argjson", "dni", json.dumps(list(dni)), "-f", RULES],
        input=json.dumps({"events": events}), capture_output=True, text=True, check=True)
    return json.loads(out.stdout)["structured_output"]


def kind(title, **more):
    blocks = classify([event(title, **more)])["blocks"]
    return blocks[0]["kind"] if blocks else None


CASES = [
    ("Out of office", {}, "out_of_office"),
    ("OOO", {"all_day": True}, "out_of_office"),
    ("PTO - back Monday", {"all_day": True}, "out_of_office"),
    ("Pat OOO", {"all_day": True}, "out_of_office"),
    ("Sam OOO", {"all_day": True}, None),
    ("Team holiday party planning", {}, None),
    ("Company all-hands", {"all_day": True}, None),
    ("Interview: backend candidate", {}, "interview"),
    ("Phone screen", {"others": 1}, "interview"),
    ("Feedback loop review", {}, None),
    ("Pat / Sam", {}, "one_on_one"),
    ("Sam <> Pat", {}, "one_on_one"),
    ("1:1", {}, "one_on_one"),
    ("Weekly 1-1 with Sam", {}, "one_on_one"),
    ("Skip-level", {}, "one_on_one"),
    ("Quick sync", {"others": 1}, "one_on_one"),
    ("CI/CD working group", {}, None),
    ("Stand-up", {}, None),
    ("Focus time", {"others": 0}, None),
    ("Customer call: renewal", {}, "do_not_interrupt"),
    ("1:1", {"declined": True}, None),
    ("Interview", {"cancelled": True}, None),
]

if __name__ == "__main__":
    for title, more, want in CASES:
        got = kind(title, **more)
        assert got == want, f"{title!r} {more}: got {got}, want {want}"
    both = classify([event("Sam / Pat 1:1"), event("Stand-up"), event("  Customer \n call "),
                     event("Quick sync", others=1)])
    assert both["calendar_read"] is True and both["events_seen"] == 4, both
    assert [b["reason"] for b in both["blocks"]] == ["Sam / Pat 1:1", "Customer call", "1:1 Quick sync"], both
    assert both["blocks"][0]["start"] == "2026-12-30T10:00:00-05:00", both
    assert classify([]) == {"calendar_read": True, "events_seen": 0, "blocks": []}
    assert kind("Roadmap review", others=4) is None and classify([event("x")], dni=())["blocks"] == []
    print(f"{len(CASES) + 5} checks passed")
