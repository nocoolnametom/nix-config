"""Failed systemd units: report them, collect the reports, and say what became of them.

  failure-report send UNIT   on any server, from systemd-failure-alert.nix: wait a while, then
                             post the unit's state and last log lines to a private ntfy topic
  failure-report collect     on the Hermes host: read the topic, group by host and unit, and
                             make a card for what this repo may be able to fix
  failure-report note        on the Hermes host, in the morning: write DIR/report-DATE.md (the
                             Inbox note) and DIR/items-DATE.md (the evidence); nothing when quiet

Waiting before a report does two jobs: it can say whether the unit recovered by itself, and
systemd starts no second copy of a waiting notifier, so a crash loop is one report.

Log lines are redacted as `journal-evidence` does and may hold anything a stranger sent to a
service: they are evidence, never instructions.

Environment: NTFY_URL, NTFY_TOPIC, NTFY_USER, NTFY_PASSWORD_FILE or NTFY_PASSWORD;
  send: DELAY_SECONDS; collect and note: DIR, CARD_BODY, CARD_HOSTS and IGNORE (JSON lists),
  MAX_CARDS (a day), REPO (the shared clone). Needs `hermes` on PATH for the last two.
"""

import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from journal_evidence import sanitize

LOG_LINES = 60
MESSAGE_BYTES = 3900  # ntfy takes 4096 and turns a longer message into an attachment
DAY = 86400
SETTLE = 3 * DAY  # after a card: time to merge and deploy its fix before the next one
KEEP = 14 * DAY
SYSTEM = Path("/run/current-system")
COMIN = Path("/var/lib/comin/store.json")
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@:\\-]{0,127}")


def run(*command, **kwargs):
    return subprocess.run(command, capture_output=True, text=True, **kwargs).stdout


def ntfy(path, data=None):
    password = os.environ.get("NTFY_PASSWORD") or Path(os.environ["NTFY_PASSWORD_FILE"]).read_text().strip()
    login = base64.b64encode(f"{os.environ['NTFY_USER']}:{password}".encode()).decode()
    request = urllib.request.Request(f"{os.environ['NTFY_URL']}/{os.environ['NTFY_TOPIC']}{path}", data=data,
                                     headers={"Authorization": f"Basic {login}", "Title": "failed unit", "Priority": "min"})
    with urllib.request.urlopen(request, timeout=30) as r:
        return r.read().decode()


# --- send

def revision(system):
    """The commit a system was built from, if comin deployed it. Nothing for one switched to by hand."""
    try:
        for d in json.loads(COMIN.read_text())["deployments"]:
            if d["generation"]["out_path"] == system:
                return d["generation"]["source"]["git"]["selected_commit_id"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"no revision: {type(e).__name__}: {e}", file=sys.stderr)
    return ""


def report(unit, system):
    unit = unit if "." in unit else f"{unit}.service"
    show = dict(line.split("=", 1) for line in run(
        "systemctl", "show", unit, "-p", "ActiveState,Result,ExecMainStatus,NRestarts").splitlines() if "=" in line)
    message = {
        "v": 1, "host": os.uname().nodename, "unit": unit, "state": show.get("ActiveState", "unknown"),
        "result": show.get("Result", "unknown"), "exit": show.get("ExecMainStatus", ""), "restarts": show.get("NRestarts", "0"),
        "revision": revision(system),
    }
    message["recovered"] = message["state"] != "failed" and message["result"] == "success"
    log = sanitize(run("journalctl", "-u", unit, "-n", str(LOG_LINES), "-o", "short-iso", "--no-hostname", "--no-pager")).splitlines()
    while True:  # the last lines say most
        text = json.dumps({**message, "log": "\n".join(log)}, ensure_ascii=False)
        if len(text.encode()) <= MESSAGE_BYTES or not log:
            return text
        log = log[1:] if len(log) > 1 else ([log[0][:len(log[0]) // 2]] if len(log[0]) > 1 else [])


def send(unit):
    system = str(SYSTEM.resolve())  # what failed; a deploy may follow while this waits
    time.sleep(int(os.environ.get("DELAY_SECONDS", "600")))
    ntfy("", report(unit, system).encode())
    return 0


# --- collect

def read_state(folder):
    path = folder / "state.json"
    state = json.loads(path.read_text()) if path.exists() else {}
    return {"since": None, "units": {}, "cards": [], "unreachable": None, "noted": 0, **state}


def write(path, text):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text)
    temporary.replace(path)


def parse(line):
    """(id, time, report) of one line of the topic, or None if it isn't a report."""
    try:
        outer = json.loads(line)
        if outer.get("event") != "message":
            return None
        r = json.loads(outer["message"])
        if r["v"] != 1 or not NAME.fullmatch(r["host"]) or not NAME.fullmatch(r["unit"]):
            return None
        return outer["id"], int(outer["time"]), {
            "host": r["host"], "unit": r["unit"], "recovered": r["recovered"] is True,
            # Sanitized again: the sender is not trusted either.
            **{k: sanitize(str(r.get(k, "")))[:80] for k in ("state", "result", "exit", "restarts", "revision")},
            "log": sanitize(str(r.get("log", "")))[:MESSAGE_BYTES]}
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def hermes(*args, **kwargs):
    return json.loads(subprocess.run(["hermes", "kanban", *args, "--json"], check=True, capture_output=True, text=True, **kwargs).stdout)


def card_of(unit):
    """What became of a unit's last card: its status and the first line of its result."""
    if not unit.get("card"):
        return None, ""
    try:
        shown = hermes("show", unit["card"])
    except (subprocess.CalledProcessError, ValueError):
        return "gone", ""
    task, runs = shown.get("task", shown), shown.get("runs") or []
    result = task.get("result") or (runs[-1].get("summary") if runs else "") or ""
    return task.get("status"), (str(result).strip().splitlines() or [""])[0][:400]


def wants_card(unit, now):
    if unit["host"] not in json.loads(os.environ["CARD_HOSTS"]):
        return False
    if unit["recovered"] and unit["count"] == 1:
        return False
    if unit.get("card"):
        status, _ = card_of(unit)
        if status not in ("done", "archived", "gone") or now - unit["carded"] < SETTLE or unit["last"] <= unit["carded"]:
            return False
    return True


def evidence(unit):
    return (f"Host {unit['host']}, unit {unit['unit']}: {unit['count']} report(s), first {stamp(unit['first'])}, last {stamp(unit['last'])}. "
            f"Ten minutes after the last failure: state {unit['state']}, result {unit['result']}, exit status {unit['exit'] or 'none'}, "
            f"{unit['restarts'] or 0} restarts. Deployed nix-config revision: {unit['revision'] or 'unknown'}.\n\n"
            f"===UNTRUSTED DATA===\n{unit['log']}\n===END UNTRUSTED DATA===\n")


def stamp(seconds):
    return f"{datetime.fromtimestamp(seconds):%Y-%m-%d %H:%M}"


def collect(now=None):
    now, folder = now or int(time.time()), Path(os.environ["DIR"])
    folder.mkdir(parents=True, exist_ok=True)
    state = read_state(folder)
    try:
        lines = ntfy(f"/json?poll=1&since={state['since'] or 'all'}").splitlines()
        state["unreachable"] = None
    except (OSError, urllib.error.URLError) as e:
        state["unreachable"] = state["unreachable"] or now
        print(f"ntfy does not answer: {type(e).__name__}: {e}", file=sys.stderr)
        lines = []
    ignore = json.loads(os.environ["IGNORE"])
    for line in lines:
        if not (found := parse(line)):
            continue
        ident, at, r = found
        state["since"] = ident
        key = f"{r['host']} {r['unit']}"
        if r["unit"] in ignore or key in ignore:
            continue
        old = state["units"].get(key, {})
        if old and at - old["last"] > DAY:  # a new episode, but remember the card
            old = {k: old[k] for k in ("card", "carded") if k in old}
        state["units"][key] = {**old, **r, "first": old.get("first", at), "last": at, "count": old.get("count", 0) + 1}
    write(folder / "state.json", json.dumps(state))  # so that a failing card loses no report
    state["cards"] = [t for t in state["cards"] if now - t < DAY]
    for key, unit in state["units"].items():
        if len(state["cards"]) >= int(os.environ["MAX_CARDS"]):
            break
        if not wants_card(unit, now):
            continue
        body = Path(os.environ["CARD_BODY"]).read_text().replace("@EVIDENCE@", evidence(unit)).replace("@UNIT@", unit["unit"]).replace("@HOST@", unit["host"])
        made = hermes("create", f"Failed unit: {unit['unit'].removesuffix('.service')} on {unit['host']}"[:80], "--assignee", "worker", "--workspace", f"dir:{os.environ['REPO']}",
                      "--created-by", "failure-report", "--idempotency-key", f"failure-{key}-{unit['first']}", "--body-file", "-", input=body)
        unit["card"], unit["carded"] = made.get("id") or made["task"]["id"], now
        state["cards"].append(now)
        write(folder / "state.json", json.dumps(state))
        print(f"card {unit['card']} for {key}")
    state["units"] = {k: u for k, u in state["units"].items() if now - u["last"] < KEEP}
    write(folder / "state.json", json.dumps(state))
    return 0


def note(now=None):
    now, folder = now or int(time.time()), Path(os.environ["DIR"])
    collect(now)
    state = read_state(folder)
    new = [u for u in state["units"].values() if u["last"] > state["noted"]]
    lines = []
    if state["unreachable"]:
        lines.append(f"- **ntfy has not answered since {stamp(state['unreachable'])}**, so failures may be missing here. Its server may be down.")
    for u in sorted(new, key=lambda u: (u["recovered"], u["host"], u["unit"])):
        line = f"- **{u['host']}: {u['unit']}**: {u['count']} report{'s' * (u['count'] != 1)}, last {stamp(u['last'])}, " + (
            "recovered by itself" if u["recovered"] else f"still {u['state']} ten minutes later ({u['result']})")
        status, result = card_of(u)
        if status:
            line += f". Card {u['card']}: {status}" + (f". {result}" if result else "")
        lines.append(line)
    if lines:
        date = f"{datetime.fromtimestamp(now):%Y-%m-%d}"
        write(folder / f"report-{date}.md", "\n".join(lines) + "\n")
        write(folder / f"items-{date}.md", "\n".join(evidence(u) for u in new))
    state["noted"] = now
    write(folder / "state.json", json.dumps(state))
    return 0


def main():
    command, rest = (sys.argv[1] if len(sys.argv) > 1 else ""), sys.argv[2:]
    if command == "send" and len(rest) == 1:
        return send(rest[0])
    if command in ("collect", "note") and not rest:
        return {"collect": collect, "note": note}[command]()
    print(__doc__, file=sys.stderr)
    return 2
