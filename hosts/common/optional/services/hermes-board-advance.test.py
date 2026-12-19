#!/usr/bin/env python3
"""Regression test for hermes-board-advance.sh.

Runs the script against a fake `hermes` CLI and real git repos, per scenario,
in a temporary directory. Covers: fast-forward sync, dirty/needs-reconcile/
missing worktree handling, per-model-host caps (bill 1, barliman 2, global 3),
reclaim of a worker_lost card, bounded budgets, duplicate archives, and never
- dispatching a ready card whose worktree is not clean.

Usage:
    python3 hermes-board-advance.test.py

Exit 0 = every scenario matches its expected outcome. Exit 1 otherwise.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "hermes-board-advance.sh"

FAKE_HERMES = r"""#!/usr/bin/env python3
import json, os, sys

state_path = os.environ['FAKE_DIR'] + '/state.json'
state = json.load(open(state_path))
args = sys.argv[1:]

def save():
    with open(state_path, 'w') as f:
        json.dump(state, f)

if args[:3] == ['kanban', 'list', '--json']:
    print(json.dumps(state['cards']))
elif args[:2] == ['kanban', 'show']:
    card_id = args[2]
    card = next((c for c in state['cards'] if c['id'] == card_id), None)
    if card is None:
        print('card not found', file=sys.stderr)
        sys.exit(1)
    print(json.dumps(card))
elif args[:2] == ['kanban', 'comment']:
    i = args.index('--author') + 2
    card_id = args[i]
    body = ' '.join(args[i + 1:])
    state['comments'].append({'id': card_id, 'body': body})
    save()
    print('ok')
elif args[:2] == ['kanban', 'archive']:
    card_id = args[2]
    state['archived'].append(card_id)
    save()
    print('ok')
elif args[:2] == ['kanban', 'reclaim']:
    card_id = args[2]
    state['reclaimed'].append(card_id)
    save()
    print('ok')
elif args[:2] == ['kanban', 'dispatch']:
    if '--dry-run' in args:
        for sid in state.get('dry_spawn', []):
            print(f'  - {sid}  ->  (dry)')
    else:
        state['real_dispatch'] = state.get('real_dispatch', 0) + 1
        save()
        print('ok')
elif args[:2] == ['kanban', 'comment']:
    print('ok')
else:
    print(f'unexpected args: {args}', file=sys.stderr)
    sys.exit(1)
"""


class Harness:
    def __init__(self, directory: Path, cards: list[dict], env_extra: dict | None = None):
        self.dir = directory
        self.state_path = directory / "state.json"
        self.state = {
            "cards": cards,
            "comments": [],
            "archived": [],
            "reclaimed": [],
            "real_dispatch": 0,
        }
        self.env = {
            "PATH": os.environ.get("PATH", "/run/current-system/sw/bin"),
            "FAKE_DIR": str(directory),
            "BOARD_ADVANCE_STATE": str(directory / "board-advance.log"),
            "BOARD_ADVANCE_NTFY": "",
            "BOARD_ADVANCE_MAX_RUNNING": "3",
            "BOARD_ADVANCE_PER_HOST_CAPS_JSON": '{"barliman":2,"bill":1}',
            "BOARD_ADVANCE_PROFILE_HOSTS_JSON": '{"worker":"barliman","retro":"bill"}',
            "BOARD_ADVANCE_MAX_ACTIONS_PER_RUN": "3",
            "BOARD_ADVANCE_MAX_ACTIONS_PER_DAY": "10",
            "HOME": str(directory),
            "HERMES_HOME": str(directory / "hermes"),
            "USER": "test",
            "LOGNAME": "test",
            "LANG": "C.UTF-8",
        }
        if env_extra:
            self.env.update(env_extra)
        (directory / "bin").mkdir(exist_ok=True)

    def write_state(self):
        self.state_path.write_text(json.dumps(self.state))

    def write_fakes(self) -> Path:
        # The fake must be named `hermes` so the script's calls resolve to it.
        fake = self.dir / "bin" / "hermes"
        fake.parent.mkdir(parents=True, exist_ok=True)
        fake.write_text(FAKE_HERMES)
        fake.chmod(0o755)
        return fake

    def run(self, extra_env: dict | None = None):
        self.write_state()
        fake = self.write_fakes()
        env = dict(self.env)
        # fake hermes first, then the real tools
        env["PATH"] = f"{fake.parent}:{env['PATH']}"
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(SCRIPT)],
            env=env, capture_output=True, text=True,
            cwd=self.dir,
        )


def make_card(cid, status, title, assignee, priority=5, model_override=None,
              workspace_path=None, comments=None, events=None, runs=None,
              children=None, parents=None, workspace_branch="main"):
    return {
        "id": cid,
        "status": status,
        "title": title,
        "assignee": assignee,
        "priority": priority,
        "model_override": model_override,
        "workspace_path": workspace_path,
        "comments": comments or [],
        "events": events or [],
        "runs": runs or [],
        "children": children or [],
        "parents": parents or [],
        "created_at": "2026-12-18T00:00:00Z",
    }


def init_repo(repo: Path, branch="main", commits=2):
    """Create a repo with `commits` commits on `branch`. Returns origin bare repo path."""
    repo.mkdir(parents=True, exist_ok=True)
    r = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True)
    subprocess.run(["git", "init", "-b", branch, str(repo)], capture_output=True, text=True, check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "test"], capture_output=True, check=True)
    for i in range(commits):
        (repo / "file.txt").write_text(f"commit {i}\n")
        subprocess.run(["git", "-C", str(repo), "add", "file.txt"], capture_output=True, check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", f"commit {i}"], capture_output=True, check=True)
    origin = repo.parent / f"{repo.name}.origin.git"
    subprocess.run(["git", "clone", "--bare", str(repo), str(origin)], capture_output=True, text=True, check=True)
    return origin


def add_origin(repo: Path, origin: Path, branch="main"):
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], capture_output=True, text=True, check=True)
    subprocess.run(["git", "-C", str(repo), "fetch", "origin"], capture_output=True, text=True, check=True)


def main():
    failures = []

    def check(name, ok, detail=""):
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""))
        if not ok:
            failures.append(name)

    def with_tmp(fn):
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            fn(directory)

    def ff_scenario():
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            repo = d / "repo"
            origin = init_repo(repo, "main", commits=2)
            add_origin(repo, origin)
            # card at ancestor (origin/main is 2 commits in; repo is at commit 1)
            subprocess.run(["git", "-C", str(repo), "reset", "--hard", "HEAD~1"], capture_output=True, check=True)

            card = make_card("t_ff", "ready", "ff card", "worker", workspace_path=str(repo))
            h = Harness(d, [card])
            h.state["dry_spawn"] = ["t_ff"]
            h.write_state()
            r = h.run()
            state = json.loads(h.state_path.read_text())
            check("fast-forward: clean ancestor worktree fast-forwards",
                  subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
                  == subprocess.run(["git", "-C", str(repo), "rev-parse", "origin/main"], capture_output=True, text=True).stdout.strip(),
                  r.stdout.strip().splitlines()[-1] if r.stdout.splitlines() else "")
            check("fast-forward: card dispatches (global free, per-host free)",
                  state.get("real_dispatch", 0) == 1, f"stdout: {r.stdout[-300:]}")

    def dirty_scenario():
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            repo = d / "repo"
            origin = init_repo(repo, "main", commits=1)
            add_origin(repo, origin)
            subprocess.run(["git", "-C", str(repo), "fetch", "origin"], capture_output=True, check=True)
            # make it dirty
            (repo / "file.txt").write_text("dirty edit\n")

            card = make_card("t_dirty", "ready", "dirty card", "worker", workspace_path=str(repo))
            h = Harness(d, [card])
            h.state["dry_spawn"] = ["t_dirty"]
            r = h.run()
            state = json.loads(h.state_path.read_text())
            check("dirty: worktree not fast-forwarded",
                  subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True).stdout.strip() != "")
            check("dirty: commented, not dispatched",
                  any(c["id"] == "t_dirty" and "dirty" in c["body"] for c in state["comments"])
                  and state.get("real_dispatch", 0) == 0)

    def needs_reconcile_scenario():
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            repo = d / "repo"
            origin = init_repo(repo, "main", commits=1)
            add_origin(repo, origin)
            subprocess.run(["git", "-C", str(repo), "fetch", "origin"], capture_output=True, check=True)
            # local commits on top of origin/main
            subprocess.run(["git", "-C", str(repo), "checkout", "-b", "local-work"], capture_output=True, check=True)
            (repo / "local.txt").write_text("local work\n")
            subprocess.run(["git", "-C", str(repo), "add", "local.txt"], capture_output=True, check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "local commit"], capture_output=True, check=True)

            card = make_card("t_recon", "ready", "reconcile card", "worker", workspace_path=str(repo))
            h = Harness(d, [card])
            h.state["dry_spawn"] = ["t_recon"]
            r = h.run()
            state = json.loads(h.state_path.read_text())
            check("needs reconcile: not fast-forwarded (local commit left)",
                  subprocess.run(["git", "-C", str(repo), "log", "--oneline", "origin/main..HEAD"], capture_output=True, text=True).stdout.strip() != "")
            check("needs reconcile: commented, not dispatched",
                  any(c["id"] == "t_recon" and "reconcile" in c["body"] for c in state["comments"])
                  and state.get("real_dispatch", 0) == 0)

    def bill_at_cap_scenario():
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            repo = d / "repo"
            origin = init_repo(repo, "main", commits=1)
            add_origin(repo, origin)
            # running bill card (retro, model bill.*)
            running = make_card("t_bill_run", "running", "retro", "retro", model_override="bill.Qwen3.5-122B", priority=5)
            ready_bill = make_card("t_bill_ready", "ready", "bill card", "worker", model_override="bill.Qwen4-35B-A3B-Q8_0", priority=6, workspace_path=str(repo))

            h = Harness(d, [running, ready_bill])
            h.state["dry_spawn"] = ["t_bill_ready"]
            r = h.run()
            state = json.loads(h.state_path.read_text())
            check("bill at cap: bill ready card not dispatched",
                  state.get("real_dispatch", 0) == 0, r.stdout.strip().splitlines()[-1] if r.stdout else "")
            check("bill at cap: bill card archived/commented only via a legitimate sync path",
                  not any(c["id"] == "t_bill_ready" for c in state["comments"])
                  and "t_bill_ready" not in state["archived"])

    def global_cap_scenario():
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            running = make_card("t_run1", "running", "running card", "worker", priority=5)
            ready = make_card("t_global", "ready", "ready card", "worker", priority=6)

            h = Harness(d, [running, ready], {"BOARD_ADVANCE_MAX_RUNNING": "1"})
            h.state["dry_spawn"] = ["t_global"]
            r = h.run()
            state = json.loads(h.state_path.read_text())
            check("global cap 1: not dispatched", state.get("real_dispatch", 0) == 0, r.stdout.strip().splitlines()[-1] if r.stdout else "")

    def worker_lost_scenario():
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            events = [{"kind": "worker_lost", "run_id": "run_1"}]
            card = make_card("t_lost", "running", "lost card", "worker",
                             runs=[{"id": "run_1", "status": "running"}], events=events)
            h = Harness(d, [card])
            h.state["dry_spawn"] = ["t_lost"]
            r = h.run()
            state = json.loads(h.state_path.read_text())
            check("worker_lost: commented and reclaimed",
                  "t_lost" in state["reclaimed"]
                  and any(c["id"] == "t_lost" for c in state["comments"]))

    def human_hold_scenario():
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            card = make_card("t_held", "ready", "held card", "worker",
                             comments=[{"author": "tom", "body": "hold this card, Tom"}])
            h = Harness(d, [card])
            h.state["dry_spawn"] = ["t_held"]
            r = h.run()
            state = json.loads(h.state_path.read_text())
            check("human hold: held card never actioned",
                  state.get("real_dispatch", 0) == 0
                  and not any(c["id"] == "t_held" for c in state["comments"]))

    def budget_scenario():
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            repo1 = d / "r1"
            repo2 = d / "r2"
            init_repo(repo1, "main", commits=1)
            init_repo(repo2, "main", commits=1)
            (repo1 / "f").write_text("dirty\n")
            (repo2 / "g").write_text("dirty\n")
            card1 = make_card("t_b1", "ready", "b1", "worker", workspace_path=str(repo1))
            card2 = make_card("t_b2", "ready", "b2", "worker", workspace_path=str(repo2))
            h = Harness(d, [card1, card2], {"BOARD_ADVANCE_MAX_ACTIONS_PER_RUN": "1"})
            h.state["dry_spawn"] = []
            r = h.run()
            state = json.loads(h.state_path.read_text())
            comment_count = len(state["comments"])
            check("budget 1/run: at most 1 action", comment_count <= 1, f"comments={comment_count}")

    def duplicate_scenario():
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            completed = make_card("t_twin_done", "completed", "same card", "worker", workspace_path="/ws/x")
            dup = make_card("t_dup", "ready", "same card", "worker", workspace_path="/ws/x")
            h = Harness(d, [completed, dup])
            h.state["dry_spawn"] = []
            r = h.run()
            state = json.loads(h.state_path.read_text())
            check("duplicate: exact duplicate archived", "t_dup" in state["archived"],
                  json.dumps(state))

    def priority_drift_scenario():
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            repo = d / "repo"
            init_repo(repo, "main", commits=1)
            card = make_card("t_drift", "ready", "drifted card", "worker",
                             priority=2, workspace_path=str(repo))
            h = Harness(d, [card])
            # prior snapshot: lead declared priority 5 for this card
            (d / "board-advance.log").write_text(
                '{"ts":"2026-12-18T00:00:00Z","priorities":{"t_drift":5}}\n')
            h.state["dry_spawn"] = []
            r = h.run()
            check("priority drift: silent override pages the owner",
                  "priority for t_drift changed 5 -> 2" in r.stdout,
                  r.stdout.strip().splitlines()[-1] if r.stdout else "")

    def priority_reorder_comment_scenario():
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            repo = d / "repo"
            init_repo(repo, "main", commits=1)
            card = make_card("t_ok", "ready", "reordered card", "worker",
                             priority=3, workspace_path=str(repo),
                             comments=[{"author": "lead", "body": "reorder queue: move this up"}])
            h = Harness(d, [card])
            (d / "board-advance.log").write_text(
                '{"ts":"2026-12-18T00:00:00Z","priorities":{"t_ok":5}}\n')
            h.state["dry_spawn"] = []
            r = h.run()
            check("priority drift: reorder comment silences the alert",
                  "priority for t_ok" not in r.stdout,
                  r.stdout.strip().splitlines()[-1] if r.stdout else "")

    def duplicate_no_children_not_archived():
        """A completed twin but with a held duplicate card: no archive."""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            completed = make_card("t_twin_done2", "completed", "twin", "worker")
            held = make_card("t_helddup", "ready", "twin", "worker",
                             comments=[{"author": "tom", "body": "hold"}])
            h = Harness(d, [completed, held])
            h.state["dry_spawn"] = []
            r = h.run()
            state = json.loads(h.state_path.read_text())
            check("duplicate held: not archived", "t_helddup" not in state["archived"])


    def combined_caps_defaults_zero_scenario():
        """bill running + 2 barliman + 1 barliman ready (default caps 2/1, global 3):
        runs at the global cap and the barliman cap at the same time — 0 more."""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            repo = d / "repo"
            origin = init_repo(repo, "main", commits=1)
            add_origin(repo, origin)
            running_bill = make_card("t_0abc01", "running", "retro", "retro", model_override="bill.Qwen3.5-122B", priority=5)
            running1 = make_card("t_0abc02", "running", "worker 1", "worker", priority=5)
            running2 = make_card("t_0abc03", "running", "worker 2", "worker", priority=5)
            ready = make_card("t_0abc04", "ready", "ready barliman", "worker", priority=6, workspace_path=str(repo))
            h = Harness(d, [running_bill, running1, running2, ready])
            h.state["dry_spawn"] = ["t_0abc04"]
            r = h.run()
            state = json.loads(h.state_path.read_text())
            check("combined defaults: bill at cap + barliman at cap + global at cap: 0 dispatched",
                  state.get("real_dispatch", 0) == 0, r.stdout.strip().splitlines()[-1] if r.stdout else "")

    def combined_caps_exact_one_scenario():
        """Same setup with per-host cap 3 and global 4: exactly 1 more dispatched."""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            repo = d / "repo"
            origin = init_repo(repo, "main", commits=1)
            add_origin(repo, origin)
            running_bill = make_card("t_0abc01", "running", "retro", "retro", model_override="bill.Qwen3.5-122B", priority=5)
            running1 = make_card("t_0abc02", "running", "worker 1", "worker", priority=5)
            running2 = make_card("t_0abc03", "running", "worker 2", "worker", priority=5)
            ready = make_card("t_0abc04", "ready", "ready barliman", "worker", priority=6, workspace_path=str(repo))
            h = Harness(d, [running_bill, running1, running2, ready],
                        {"BOARD_ADVANCE_MAX_RUNNING": "4",
                         "BOARD_ADVANCE_PER_HOST_CAPS_JSON": '{"barliman":3,"bill":1}'})
            h.state["dry_spawn"] = ["t_0abc04"]
            r = h.run()
            state = json.loads(h.state_path.read_text())
            check("combined caps (barliman 3, global 4): exactly 1 more dispatched",
                  state.get("real_dispatch", 0) == 1, r.stdout.strip().splitlines()[-1] if r.stdout else "")

    def per_day_budget_scenario():
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            repo = d / "repo"
            origin = init_repo(repo, "main", commits=1)
            add_origin(repo, origin)
            today = __import__("datetime").datetime.now().strftime("%Y-%m-%d")
            with open(d / "board-advance.log", "w") as f:
                for i in range(10):
                    f.write(f'{{"ts":"{today}T01:00:00Z","card":"t_x","action":"comment","reason":"r"}}\n')
            card = make_card("t_0abc06", "ready", "day budget card", "worker", priority=6, workspace_path=str(repo))
            h = Harness(d, [card])
            h.state["dry_spawn"] = ["t_0abc06"]
            r = h.run()
            state = json.loads(h.state_path.read_text())
            check("per-day budget: day full (10/10): no dispatch",
                  state.get("real_dispatch", 0) == 0, r.stdout.strip().splitlines()[-1] if r.stdout else "")
            check("per-day budget: day full: 0 comments", len(state["comments"]) == 0,
                  f"comments={len(state['comments'])}")
            check("per-day budget: no spurious priority-drift finding",
                  "priority for t_0abc06" not in r.stdout, r.stdout.strip().splitlines()[-1] if r.stdout else "")

    def duplicate_with_children_not_archived_scenario():
        """A completed twin exists but the dup has children: never archived."""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            completed = make_card("t_0abc08", "completed", "twin", "worker", workspace_path="/ws/yc")
            dup = make_card("t_0abc07", "ready", "twin", "worker", workspace_path="/ws/yc",
                            children=[{"id": "t_0abc09"}])
            h = Harness(d, [completed, dup])
            h.state["dry_spawn"] = []
            r = h.run()
            state = json.loads(h.state_path.read_text())
            check("duplicate with children: not archived", "t_0abc07" not in state["archived"],
                  json.dumps(state))

    def tomorrow_word_not_hold_scenario():
        """'tomorrow' mentions no human hold; the card dispatches."""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            repo = d / "repo"
            origin = init_repo(repo, "main", commits=1)
            add_origin(repo, origin)
            card = make_card("t_0abc05", "ready", "card", "worker", priority=6,
                             workspace_path=str(repo),
                             comments=[{"author": "lead", "body": "tomorrow should think about this"}])
            h = Harness(d, [card])
            h.state["dry_spawn"] = ["t_0abc05"]
            r = h.run()
            state = json.loads(h.state_path.read_text())
            check("tomorrow mention: not a human hold (dispatches)",
                  state.get("real_dispatch", 0) == 1, r.stdout.strip().splitlines()[-1] if r.stdout else "")

    ff_scenario()
    dirty_scenario()
    needs_reconcile_scenario()
    bill_at_cap_scenario()
    global_cap_scenario()
    worker_lost_scenario()
    human_hold_scenario()
    budget_scenario()
    priority_drift_scenario()
    priority_reorder_comment_scenario()
    duplicate_scenario()
    duplicate_no_children_not_archived()
    combined_caps_defaults_zero_scenario()
    combined_caps_exact_one_scenario()
    per_day_budget_scenario()
    duplicate_with_children_not_archived_scenario()
    tomorrow_word_not_hold_scenario()

    print()
    if failures:
        print(f"{len(failures)} scenario(s) failed: {', '.join(failures)}")
        return 1
    print("all scenarios passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
