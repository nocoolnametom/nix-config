"""Offline tests for second_brain.py (the `brain` CLI).

Each test builds a vault in a temporary directory; the drift tests also make
throwaway git repositories there with the real `git` (skipped if it is not on
PATH). Nothing reads a real vault, Jira, or the network, and only the Python
standard library is needed.

Run:
  python3 -I pkgs/second-brain/second_brain.test.py
"""
import contextlib
import datetime as dt
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True  # keep __pycache__ out of the repo
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE]
import second_brain as sb  # noqa: E402


def run(vault, *argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        sb.main(["--dir", vault, *argv])
    return out.getvalue()


def drop(vault, name, payload):
    path = os.path.join(vault, "inbox", "jira", name)
    with open(path, "w") as f:
        f.write(payload if isinstance(payload, str) else json.dumps(payload))


def note(vault, rel):
    return sb.read(os.path.join(vault, rel))


def rest_issue(key, summary, status, category, updated, **fields):
    return {"key": key, "fields": {
        "summary": summary,
        "status": {"name": status, "statusCategory": {"key": category}},
        "issuetype": {"name": "Story"}, "assignee": {"displayName": "Pat Example"},
        "updated": updated, **fields}}


def ago(days):
    return (sb.now() - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.000%z")


def test_init_is_idempotent_and_keeps_owner_edits(vault):
    run(vault, "init")
    for d in sb.DIRS:
        assert os.path.isdir(os.path.join(vault, d)), d
    guide = os.path.join(vault, "AGENTS.md")
    with open(guide, "a") as f:
        f.write("\nmine\n")
    run(vault, "init")
    assert note(vault, "AGENTS.md").endswith("\nmine\n")
    assert vault in note(vault, "inbox/README.md")


def test_ingest_reads_rest_and_flat_shapes(vault):
    run(vault, "init")
    drop(vault, "a.json", {"issues": [rest_issue(
        "abc-1", "Fix: the sync", "In Progress", "indeterminate", "2026-12-29T10:00:00.000-0500",
        parent={"key": "ABC-9"}, labels=["calendar"],
        issuelinks=[{"type": {"outward": "blocks"}, "outwardIssue": {"key": "ABC-2"}}],
        description={"type": "doc", "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "Events drift by an hour."}]}]})]})
    drop(vault, "b.json", [{"key": "ABC-2", "summary": "Flat one", "status": "Backlog",
                            "updated": "2026-12-28 09:00"}])
    out = run(vault, "ingest")
    assert "2 ticket(s) written" in out, out
    text = note(vault, "tickets/ABC-1.md")
    fm = sb.fm_dict(sb.split_note(text)[0])
    assert fm["title"] == "Fix: the sync" and fm["status_category"] == "in-progress", fm
    assert fm["labels"] == ["calendar"] and fm["parent"] == "ABC-9", fm
    assert "Parent: [[ABC-9]]" in text and "blocks [[ABC-2]]" in text
    assert "Events drift by an hour." in text and text.rstrip().endswith("## Notes")
    assert sb.fm_dict(sb.split_note(note(vault, "tickets/ABC-2.md"))[0])["status_category"] == "todo"
    assert os.listdir(os.path.join(vault, "inbox", "jira")) == []
    assert len(os.listdir(os.path.join(vault, "inbox", "processed", "jira"))) == 2
    cursor = json.loads(note(vault, "inbox/jira.cursor.json"))
    assert cursor["jql"] == 'updated >= "2026-12-28"', cursor
    assert "[[ABC-1]]" in note(vault, "indexes/tickets.md")


def test_resync_keeps_owner_text_and_ignores_older_input(vault):
    run(vault, "init")
    drop(vault, "a.json", [rest_issue("ABC-1", "One", "To Do", "new", "2026-12-20T10:00:00.000-0500")])
    run(vault, "ingest")
    path = os.path.join(vault, "tickets", "ABC-1.md")
    text = sb.read(path).replace("---\n<!--", "tags: [mine]\nefforts:\n  - big-thing\n---\n<!--", 1)
    with open(path, "w") as f:
        f.write(text + "Asked Sam; waiting on the vendor.\n")
    drop(vault, "b.json", [rest_issue("ABC-1", "One, renamed", "In Review", "indeterminate",
                                      "2026-12-22T10:00:00.000-0500")])
    run(vault, "ingest")
    text = sb.read(path)
    fm = sb.fm_dict(sb.split_note(text)[0])
    assert fm["status"] == "In Review" and fm["title"] == "One, renamed", fm
    assert fm["tags"] == ["mine"] and fm["efforts"] == ["big-thing"], fm
    assert text.count(sb.START) == 1 and "# ABC-1 One, renamed" in text
    assert text.endswith("Asked Sam; waiting on the vendor.\n")
    drop(vault, "c.json", [rest_issue("ABC-1", "Stale", "To Do", "new", "2026-12-21T10:00:00.000-0500")])
    out = run(vault, "ingest")
    assert "1 older than the mirror" in out, out
    assert sb.read(path) == text
    assert json.loads(note(vault, "inbox/jira.cursor.json"))["jql"] == 'updated >= "2026-12-21"'


def test_unreadable_input_is_set_aside(vault):
    run(vault, "init")
    drop(vault, "bad.json", "{not json")
    drop(vault, "good.json", [{"key": "ABC-3", "summary": "ok"}])
    out = run(vault, "ingest")
    assert "1 unreadable" in out and "1 ticket(s) written" in out, out
    assert len(os.listdir(os.path.join(vault, "inbox", "failed"))) == 1
    assert os.path.exists(os.path.join(vault, "tickets", "ABC-3.md"))


def test_context_pack(vault):
    run(vault, "init")
    drop(vault, "a.json", [
        rest_issue("ABC-1", "Calendar sync drifts", "In Progress", "indeterminate", ago(1),
                   parent={"key": "ABC-9"}),
        rest_issue("ABC-9", "Timezone epic", "In Progress", "indeterminate", ago(1)),
        rest_issue("ABC-5", "Unrelated billing export", "To Do", "new", ago(1))])
    run(vault, "ingest")
    path = run(vault, "new", "meeting", "Vendor call").strip()
    with open(path, "a") as f:
        f.write("Vendor confirmed the webhook resends on [[ABC-1]].\n")
    path = run(vault, "new", "effort", "Daylight saving edge cases", "--kind", "spike").strip()
    assert "kind: spike" in sb.read(path) and "## Finding" in sb.read(path)
    with open(path, "a") as f:
        f.write("Recurring events shift when the timezone database changes.\n" + "filler " * 800)
    out = run(vault, "context", "ABC-1", "timezone", "database")
    order = [line[3:] for line in out.splitlines() if line.startswith("## ") and line.endswith(".md")]
    assert order[0] == os.path.join("tickets", "ABC-1.md"), order
    assert os.path.join("tickets", "ABC-9.md") in order, order
    assert any(p.startswith("meetings") for p in order), order
    assert any(p.startswith("efforts") for p in order), order
    assert os.path.join("tickets", "ABC-5.md") not in order, order
    assert "brain:jira" not in out
    small = run(vault, "context", "ABC-1", "timezone", "database", "--max-chars", "900")
    assert len(small) < 900 + 400, len(small)
    assert "Not included (open if needed):" in small, small
    assert "Nothing in the notebook matches" in run(vault, "context", "zzzqqq")


def git(repo, *args):
    subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


def test_drift(vault):
    if not shutil.which("git"):
        print("  (git not on PATH: drift test skipped)")
        return
    run(vault, "init")
    roots = os.path.join(os.path.dirname(vault), "src")
    repo = os.path.join(roots, "group", "app")
    os.makedirs(repo)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    for branch in ("abc-1-finished", "ABC-2-early-start", "abc-4-merged", "abc-77-no-ticket"):
        git(repo, "checkout", "-q", "-b", branch, "main")
        git(repo, "commit", "-q", "--allow-empty", "-m", branch)
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge", "abc-4-merged")
    git(repo, "branch", "abc-6-just-created", "main")
    # A branch counts as merged only once pushed: give abc-4 an upstream.
    git(repo, "update-ref", "refs/remotes/origin/abc-4-merged", "abc-4-merged")
    git(repo, "remote", "add", "origin", os.path.join(roots, "nowhere.git"))
    git(repo, "config", "branch.abc-4-merged.remote", "origin")
    git(repo, "config", "branch.abc-4-merged.merge", "refs/heads/abc-4-merged")
    drop(vault, "a.json", [
        rest_issue("ABC-1", "Done but unmerged", "Done", "done", ago(1)),
        rest_issue("ABC-2", "Not started on paper", "To Do", "new", ago(1)),
        rest_issue("ABC-3", "Forgotten", "In Progress", "indeterminate", ago(30)),
        rest_issue("ABC-4", "Merged, never closed", "In Review", "indeterminate", ago(1)),
        rest_issue("ABC-5", "Healthy", "In Progress", "indeterminate", ago(1)),
        rest_issue("ABC-6", "Just started", "In Progress", "indeterminate", ago(1))])
    run(vault, "ingest")
    out = run(vault, "drift", "--roots", roots)
    report = note(vault, "indexes/drift.md")
    found = {line.split("]]")[0][4:]: line for line in report.splitlines() if line.startswith("- [[")}
    assert set(found) == {"ABC-1", "ABC-2", "ABC-3", "ABC-4", "ABC-77"}, report
    assert "unmerged commits on `abc-1-finished` in app" in found["ABC-1"]
    assert "recent commits" in found["ABC-2"] and "no commit or Jira update" in found["ABC-3"]
    assert "merged or deleted upstream" in found["ABC-4"] and "no mirrored ticket" in found["ABC-77"]
    assert "5 finding(s)" in out, out

    # The clean-up list: finished branches, and ones worth a look, with the evidence.
    def commit(branch, when, file=None):
        git(repo, "checkout", "-q", "-b", branch, "main")
        if file:
            with open(os.path.join(repo, file), "w") as f:
                f.write(branch + "\n")
            git(repo, "add", file)
        subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", branch],
                       check=True, capture_output=True,
                       env={**os.environ, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when})
        git(repo, "checkout", "-q", "main")

    commit("old-experiment", "2020-01-01T00:00:00", file="old.txt")
    for branch in ("abc-77-no-ticket", "abc-1-finished"):  # real work, not in main
        git(repo, "checkout", "-q", branch)
        with open(os.path.join(repo, branch + ".txt"), "w") as f:
            f.write("work\n")
        git(repo, "add", branch + ".txt")
        git(repo, "commit", "-q", "-m", "real work")
    git(repo, "checkout", "-q", "main")
    commit("abc-8-squashed", "2026-12-01T00:00:00", file="eight.txt")
    git(repo, "merge", "-q", "--squash", "abc-8-squashed")
    git(repo, "commit", "-q", "-m", "ABC-8 (squashed)")
    git(repo, "branch", "qa", "main~1")  # long-lived: never listed, however old
    for name, branch, state in (("mr-app-9", "ABC-2-early-start", "merged"),
                                ("mr-app-10", "abc-1-other-half", "merged"),
                                ("mr-app-11", "abc-77-no-ticket", "closed")):
        with open(os.path.join(vault, "mrs", name + ".md"), "w") as f:
            f.write(f"---\ntype: mr\nproject: group/app\nrole: author\nstate: {state}\n"
                    f"source_branch: {branch}\ntickets: [\"{branch[:5].upper()}\"]\n---\n")
    out = run(vault, "branches", "--roots", roots)
    assert "4 finished, 2 worth a look, of 8 local branch(es)" in out, out
    safe, look = note(vault, "indexes/branches.md").split("## Worth a look")
    assert "`abc-4-merged` [[ABC-4]] - its commits are in the default branch" in safe, safe
    assert "`ABC-2-early-start` [[ABC-2]] - its merge request is merged ([[mr-app-9]])" in safe, safe
    assert "`abc-8-squashed` [[ABC-8]] - its changes are in the default branch (squash-merged)" in safe, safe
    assert "`abc-1-finished` [[ABC-1]] - ABC-1 is Done and another merge request for it merged ([[mr-app-10]])" in safe, safe
    assert "`abc-77-no-ticket` [[ABC-77]] - its merge request was closed without merging" in look, look
    assert "`old-experiment`  - no commit for" in look and "this is the only copy" in look, look
    assert "just-created" not in safe + look and "`qa`" not in safe + look


class FakeGitLab:
    """Answers the GitLab calls cmd_mrs makes, from dictionaries."""

    def __init__(self, me, mrs):
        self.me, self.mrs, self.calls = me, mrs, []

    def _mr(self, path):
        parts = path.split("/")
        return next(m for m in self.mrs if str(m["project_id"]) == parts[2] and str(m["iid"]) == parts[4])

    def get(self, path, **params):
        self.calls.append(path)
        if path == "/user":
            return self.me
        mr = self._mr(path)
        tail = path.split("/")[5] if len(path.split("/")) > 5 else ""
        if tail == "approvals":
            return mr["_approvals"]
        if tail == "versions":
            return [{"created_at": t} for t in mr["_pushes"]]
        if tail == "notes":
            return [{"author": {"username": u}, "created_at": t} for u, t in mr["_notes"]]
        return mr

    def get_all(self, path, pages=5, **params):
        self.calls.append(path)
        if path == "/merge_requests":
            out = [m for m in self.mrs if m["state"] == params["state"]]
            if "author_id" in params:
                return [m for m in out if m["author"]["id"] == params["author_id"]]
            if "reviewer_id" in params:
                return [m for m in out if params["reviewer_id"] in [r["id"] for r in m["reviewers"]]]
            return [m for m in out if "pat" in [a["user"]["username"] for a in m["_approvals"]["approved_by"]]]
        if "/repository/commits/" in path:
            sha = path.split("/")[5]
            return [{"type": "branch", "name": n} for m in self.mrs if m["sha"] == sha for n in m["_branches"]]
        return [{"new_path": p, "old_path": p} for p in self._mr(path)["_paths"]]


def fake_mr(iid, title, author="pat", branch="abc-1-x", **over):
    users = {"pat": 1, "sam": 2, "lee": 3}
    mr = {
        "project_id": 7, "iid": iid, "title": title, "state": "opened", "draft": False,
        "web_url": f"https://git.example.invalid/group/app/-/merge_requests/{iid}",
        "references": {"full": f"group/app!{iid}"}, "sha": f"{iid:040x}",
        "author": {"id": users[author], "username": author}, "reviewers": [],
        "source_branch": branch, "target_branch": "main", "has_conflicts": False,
        "detailed_merge_status": "mergeable", "blocking_discussions_resolved": True,
        "head_pipeline": {"status": "success"}, "created_at": "2026-12-01T10:00:00Z",
        "updated_at": "2026-12-10T10:00:00Z", "merged_at": None,
        "_approvals": {"approvals_left": 0, "approvals_required": 1,
                       "approved_by": [{"user": {"username": "sam"}}]},
        "_pushes": ["2026-12-05T10:00:00Z"], "_notes": [], "_branches": ["qa"], "_paths": ["src/a.py"],
    }
    mr.update(over)
    return mr


def test_merge_request_board(vault):
    run(vault, "init")
    # Two ways of shipping: one needs QA before a merge that deploys to
    # production; the other merges freely and deploys to production later.
    path = run(vault, "new", "flow", "Brand one").strip()
    text = (sb.read(path).replace("projects: []", 'projects: ["/app$"]')
            .replace('qa_branch: ""', "qa_branch: qa")
            .replace("migration_paths: []", 'migration_paths: ["^db/migrations/"]')
            .replace('migration_blocked_hours: ""', 'migration_blocked_hours: "09:00-18:00"')
            .replace("merge_deploys_to: nothing", "merge_deploys_to: production"))
    with open(path, "w") as f:
        f.write(text)
    path = run(vault, "new", "flow", "Brand two").strip()
    text = (sb.read(path).replace("projects: []", 'projects: ["^other/"]')
            .replace("merge_deploys_to: nothing", "merge_deploys_to: test"))
    with open(path, "w") as f:
        f.write(text)
    short = {"approvals_left": 1, "approvals_required": 1, "approved_by": []}
    me_ok = {"approvals_left": 0, "approvals_required": 1, "approved_by": [{"user": {"username": "pat"}}]}
    pat = [{"id": 1, "username": "pat"}]
    mrs = [
        # Mine.
        fake_mr(1, "ABC-1 ready"),
        fake_mr(2, "ABC-2 migration", branch="abc-2-x", _paths=["db/migrations/001.sql"]),
        fake_mr(3, "ABC-3 off QA after the reset", branch="abc-3-x", _branches=["main"]),
        fake_mr(4, "ABC-4 approvals wiped by a push", branch="abc-4-x", _approvals=short,
                reviewers=[{"id": 2, "username": "sam"}]),
        fake_mr(5, "ABC-5 needs rebase", branch="abc-5-x", detailed_merge_status="need_rebase"),
        fake_mr(6, "ABC-6 part two", branch="abc-6-b", target_branch="abc-6-a"),
        fake_mr(7, "ABC-6 part one", branch="abc-6-a", _approvals=short),
        fake_mr(8, "ABC-8 merged", branch="abc-8-x", state="merged", merged_at="2026-12-09T20:00:00Z"),
        fake_mr(9, "ABC-9 threads", branch="abc-9-x", blocking_discussions_resolved=False),
        # The other brand: no QA step, a migration is not held back, merging is not a release.
        fake_mr(10, "XY-1 other brand", branch="xy-1-x", project_id=8, _branches=["main"],
                references={"full": "other/web!10"}, _paths=["db/migrations/002.sql"]),
        fake_mr(11, "XY-2 other brand merged", branch="xy-2-x", project_id=8, state="merged",
                references={"full": "other/web!11"}, merged_at="2026-12-09T20:00:00Z"),
        fake_mr(12, "ZZ-1 no flow", branch="zz-1-x", project_id=9, references={"full": "misc/tool!12"}),
        # A merged revert of my own work: something still has to land.
        fake_mr(13, "Revert \"Merge branch 'abc-8-x' into 'main'\"", branch="revert-1a2b3c4d",
                state="merged", merged_at="2026-11-01T20:00:00Z"),
        # Theirs.
        fake_mr(20, "Sam: never looked", author="sam", reviewers=pat, _approvals=short),
        fake_mr(21, "Sam: pushed after my approval", author="sam", reviewers=pat, _approvals=short,
                _pushes=["2026-12-08T10:00:00Z"], _notes=[("pat", "2026-12-06T10:00:00Z")]),
        fake_mr(22, "Lee: approved and unchanged", author="lee", _approvals=me_ok,
                _notes=[("pat", "2026-12-06T10:00:00Z")]),
        fake_mr(23, "Lee: I commented, they have not pushed", author="lee", reviewers=pat,
                _approvals=short, blocking_discussions_resolved=False,
                _notes=[("pat", "2026-12-06T10:00:00Z")]),
    ]
    api = FakeGitLab({"id": 1, "username": "pat"}, mrs)
    when = at("2026-12-10", "11:00")  # a Thursday, inside working hours
    with contextlib.redirect_stdout(io.StringIO()) as out:
        facts = sb.cmd_mrs(vault, api, when)
    assert "17 merge request(s)" in out.getvalue(), out.getvalue()
    nxt = {n: sb.fm_dict(sb.split_note(note(vault, f"mrs/{n}.md"))[0]) for n in facts}
    want = {
        "mr-app-1": ("me", "test in QA"),
        "mr-app-2": ("me", "test in QA"),
        "mr-app-3": ("me", "deploy to QA"),
        "mr-app-4": ("them", "review (1 approval(s) short)"),
        "mr-app-5": ("me", "rebase (approvals will reset)"),
        "mr-app-6": ("-", "blocked by [[mr-app-7]]"),
        "mr-app-7": ("me", "request a review"),
        "mr-app-8": ("-", "merged 2026-12-09; deploys to production by itself"),
        "mr-web-10": ("me", "merge"),
        "mr-web-11": ("-", "merged 2026-12-09; the production deploy is a separate step, not tracked yet"),
        "mr-app-13": ("me", "merged 2026-11-01: decide what follows this revert (add `- follow-up:` to its note)"),
        "mr-tool-12": ("me", "merge"),
        "mr-app-9": ("me", "answer review threads"),
        "mr-app-20": ("me", "review"),
        "mr-app-21": ("me", "review again (pushed since my last look)"),
        "mr-app-22": ("them", "waiting on the author"),
        "mr-app-23": ("them", "waiting on the author"),
    }
    for name, (who, what) in want.items():
        assert (nxt[name]["who"], nxt[name]["next"]) == (who, what), (name, nxt[name]["who"], nxt[name]["next"])
    assert nxt["mr-app-1"]["tickets"] == ["ABC-1"] and nxt["mr-app-1"]["role"] == "author"
    board = note(vault, "indexes/mrs.md")
    mine, others = board.split("## Waiting on others")
    assert "**review again (pushed since my last look)**: [[mr-app-21]]" in mine and "by sam" in mine
    assert "<https://git.example.invalid/group/app/-/merge_requests/21>" in mine
    assert "[[mr-app-4]] [[ABC-4]]" in others and "[[mr-app-22]]" in others

    # A QA result counts only for the commit it names; then the migration rule applies.
    for iid, sha in ((1, f"{1:040x}"[:12]), (2, "f" * 12)):
        with open(os.path.join(vault, "mrs", f"mr-app-{iid}.md"), "a") as f:
            f.write(f"- qa: passed | 2026-12-10 | {sha} | smoke test\n")
    with open(os.path.join(vault, "mrs", "mr-app-2.md"), "a") as f:
        f.write(f"- qa: passed | 2026-12-10 | {2:040x} | on the right commit\n")
    api.calls.clear()
    with contextlib.redirect_stdout(io.StringIO()):
        sb.cmd_mrs(vault, api, when)
    after = {n: sb.fm_dict(sb.split_note(note(vault, f"mrs/mr-app-{n}.md"))[0])["next"] for n in (1, 2)}
    assert after == {1: "merge (deploys to production)", 2: "merge after hours (migration)"}, after
    assert "| Flow | brand-one |" in note(vault, "mrs/mr-app-1.md")
    assert "no note under flows/" in note(vault, "mrs/mr-tool-12.md")
    assert note(vault, "mrs/mr-app-1.md").rstrip().endswith("smoke test")
    assert not any(c.endswith("/diffs") for c in api.calls), "changed paths are cached per commit"
    with contextlib.redirect_stdout(io.StringIO()):
        sb.cmd_mrs(vault, api, at("2026-12-10", "20:00"))
    assert "window is open" in note(vault, "mrs/mr-app-2.md")

    # The revert is older than the board keeps merged MRs, but stays until it has a follow-up.
    assert "[[mr-app-13]]" in mine
    with open(os.path.join(vault, "mrs", "mr-app-13.md"), "a") as f:
        f.write("- follow-up: [[mr-app-2]]\n")
    api.mrs = [m for m in api.mrs if m["iid"] != 13] + [m for m in mrs if m["iid"] == 13]
    with contextlib.redirect_stdout(io.StringIO()):
        sb.cmd_mrs(vault, api, when)
    assert "mr-app-13" not in note(vault, "indexes/mrs.md")

    # Merged by someone else: it leaves the open lists and is looked up once more.
    next(m for m in mrs if m["iid"] == 22).update(state="merged", merged_at="2026-12-10T15:00:00Z")
    with contextlib.redirect_stdout(io.StringIO()):
        sb.cmd_mrs(vault, api, when)
    fm = sb.fm_dict(sb.split_note(note(vault, "mrs/mr-app-22.md"))[0])
    assert fm["state"] == "merged" and fm["who"] == "-", fm


def at(day, hhmm):
    """A local wall-clock time on `day` as an aware datetime."""
    return dt.datetime.strptime(f"{day} {hhmm}", "%Y-%m-%d %H:%M").astimezone()


def test_daily_note(vault):
    run(vault, "init")
    base = os.path.dirname(vault)
    day = "2026-12-15"
    tdir = os.path.join(base, "timeline")
    os.makedirs(os.path.join(tdir, "claude"))
    os.makedirs(os.path.join(tdir, "wakatime"))

    def utc(hhmm):
        return at(day, hhmm).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def ev(hhmm, event, session="aaaaaaaa-1", **more):
        return json.dumps({"ts": utc(hhmm), "event": event, "session": session,
                           "repo": "/work/app", "branch": "abc-7-fix", **more})

    with open(os.path.join(tdir, "claude", day + ".jsonl"), "w") as f:
        f.write("\n".join([
            ev("09:00", "SessionStart"), ev("09:01", "UserPromptSubmit", prompt="Fix the sync"),
            ev("09:11", "Stop"), ev("09:12", "UserPromptSubmit", prompt="<task-notification> x"),
            ev("09:13", "Stop"), ev("09:14", "SessionEnd"),
            ev("10:00", "UserPromptSubmit", session="bbbbbbbb-2", prompt="Still going"),
        ]) + "\n")
    with open(os.path.join(tdir, "wakatime", day + ".spans.json"), "w") as f:
        json.dump([
            {"start": utc("09:00"), "end": utc("09:30"), "minutes": 30, "activity": "Coding",
             "project": "app", "branch": "abc-7-fix", "what": ["a.py", "b.py"]},
            {"start": utc("10:15"), "end": utc("10:16"), "minutes": 1, "activity": "Meeting", "what": ["Zoom"]},
        ], f)
    with open(os.path.join(tdir, "wakatime", day + ".heartbeats.json"), "w") as f:
        t0 = at(day, "09:00").timestamp()
        json.dump({"data": [{"time": t0 + s, "category": "Coding"} for s in (0, 120, 240, 1800)]}, f)

    roots = os.path.join(base, "src")
    gitdir = os.path.join(roots, "app", ".git")
    os.makedirs(os.path.join(gitdir, "logs"))
    os.makedirs(os.path.join(gitdir, "worktrees", "abc-9-side", "logs"))

    def line(when, msg, on=day):
        return f"{'0' * 40} {'1' * 40} Pat <p@example.invalid> {int(at(on, when).timestamp())} +0000\t{msg}\n"

    with open(os.path.join(gitdir, "HEAD"), "w") as f:
        f.write("ref: refs/heads/main\n")
    with open(os.path.join(gitdir, "logs", "HEAD"), "w") as f:
        f.write(line("17:00", "commit: yesterday's work", on="2026-12-14")
                + line("09:05", "checkout: moving from main to abc-7-fix")
                + line("09:20", "commit: Fix the sync")
                + line("09:40", "rebase (start): checkout origin/main")
                + line("09:41", "rebase (pick): Fix the sync")
                + line("09:42", "rebase (finish): returning to refs/heads/abc-7-fix")
                + line("11:00", "checkout: moving from abc-7-fix to main"))
    with open(os.path.join(gitdir, "worktrees", "abc-9-side", "HEAD"), "w") as f:
        f.write("0" * 40 + "\n")
    with open(os.path.join(gitdir, "worktrees", "abc-9-side", "logs", "HEAD"), "w") as f:
        f.write(line("10:30", "commit (amend): Side quest"))

    out = run(vault, "daily", day, "--timeline-dir", tdir, "--roots", roots)
    assert "1 note(s) written" in out, out
    text = note(vault, f"daily/{day}.md")
    for want in [
        "# Daily timeline snapshot - " + day, "Covers until: 11:00",
        "First signal 09:00, last 11:00.", "- quiet 10:30-11:00 (30 min)",
        "### ABC-7: app, 09:05-11:00", "- 09:05 checkout from main to abc-7-fix",
        "- 09:20 commit: Fix the sync", "- 09:40 rebase (09:40-09:42)",
        "### ABC-9: app (worktree abc-9-side), 10:30", "- 10:30 amend: Side quest",
        "- Left mid-work: `abc-7-fix` in app: left at 11:00 and not returned to",
        "Minutes by activity (5-minute idle cut-off): Coding 4",
        "- 09:00-09:30 Coding [abc-7-fix]: a.py; b.py",
        "### /work/app [abc-7-fix], 09:00-09:14 - waiting on me",
        "1 prompt(s), 1 background-task notice(s); Claude worked 11 min. Session aaaaaaaa.",
        "- 09:01 Fix the sync", "- Claude session waiting on me: /work/app [abc-7-fix]",
        "Nothing missing.",
    ]:
        assert want in text, (want, text)
    assert "yesterday" not in text and "pick" not in text and "Zoom" not in text, text
    assert "quiet 09:" not in text, text  # the rebase ran until 09:42: under 20 minutes to 10:00
    assert "task-notification" not in text
    # Unchanged input rewrites nothing; the owner's notes survive new input.
    assert "0 note(s) written" in run(vault, "daily", day, "--timeline-dir", tdir, "--roots", roots)
    with open(os.path.join(vault, "daily", day + ".md"), "a") as f:
        f.write("Mine.\n")
    with open(os.path.join(gitdir, "logs", "HEAD"), "a") as f:
        f.write(line("11:30", "commit: more"))
    run(vault, "daily", day, "--timeline-dir", tdir, "--roots", roots)
    text = note(vault, f"daily/{day}.md")
    assert "- 11:30 commit: more" in text and text.endswith("Mine.\n") and text.count(sb.DAILY_START) == 1
    # A day with no signal at all gets no note.
    assert "0 note(s) written" in run(vault, "daily", "2026-12-01", "--timeline-dir", tdir, "--roots", roots)


def assistant(msg_id, ts, cwd, usage, model="model-a", **more):
    return json.dumps({"type": "assistant", "timestamp": ts, "cwd": cwd, "uuid": msg_id + "-u",
                       "message": {"id": msg_id, "model": model, "usage": usage}, **more})


def test_usage_ledger(vault):
    run(vault, "init")
    base = os.path.dirname(vault)
    claude = os.path.join(base, "claude", "projects")
    os.makedirs(os.path.join(claude, "one"))
    os.makedirs(os.path.join(claude, "two", "subagents"))
    u = {"input_tokens": 10, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 1000,
         "output_tokens": 5}
    with open(os.path.join(claude, "one", "s1.jsonl"), "w") as f:
        f.write("\n".join([
            json.dumps({"type": "user", "timestamp": "2026-12-10T15:00:00Z", "message": {"content": "hi"}}),
            # One reply written twice (once per content block): counted once, last line wins.
            assistant("m1", "2026-12-10T15:00:01Z", "/work/app", {**u, "output_tokens": 1}),
            assistant("m1", "2026-12-10T15:00:02Z", "/work/app", u),
            assistant("m2", "2026-12-10T15:05:00Z", "/work/app", u),
            assistant("m3", "2026-12-11T15:00:00Z", "/work/app", u, model="model-b"),
            assistant("m4", "2026-12-11T15:00:00Z", "/work/app", u, model="<synthetic>"),
            "{broken",
        ]) + "\n")
    with open(os.path.join(claude, "two", "s2.jsonl"), "w") as f:
        # A resumed session repeats m2; a subagent reply is new.
        f.write(assistant("m2", "2026-12-10T15:05:00Z", "/work/app", u) + "\n")
    with open(os.path.join(claude, "two", "subagents", "a.jsonl"), "w") as f:
        f.write(assistant("m5", "2026-12-10T15:06:00Z", "/work/other", u, isSidechain=True) + "\n")
    log = os.path.join(base, "job.jsonl")
    with open(log, "w") as f:
        f.write(json.dumps({"ts": "2026-12-11T16:00:00Z", "call": "first-pass", "usage": u,
                            "modelUsage": {"model-small": {}}}) + "\n" + "not json\n"
                + json.dumps({"ts": "2026-12-11T16:01:00Z", "call": "first-pass", "usage": None}) + "\n")
    out = run(vault, "usage", "--claude-dir", claude, "--log", "job=" + log, "--days", "100000")
    assert "5 call(s) read now" in out and "2 day(s)" in out, out
    ledger = json.loads(note(vault, ".brain/usage.json"))
    assert ledger["2026-12-10\tclaude-code: /work/app\tmodel-a"] == [20, 200, 2000, 10, 2], ledger
    assert ledger["2026-12-10\tclaude-code: /work/other\tmodel-a"][4] == 1, ledger
    assert ledger["2026-12-11\tjob: first-pass\tmodel-small"] == [10, 100, 1000, 5, 1], ledger
    assert not any("synthetic" in k for k in ledger), ledger
    report = note(vault, "indexes/token-usage.md")
    assert "| 2026-12-10 | 30 | 300 | 3,000 | 15 | 3 |" in report, report
    assert "| model-b | 10 | 100 | 1,000 | 5 | 1 |" in report, report
    # Transcripts get cleaned up; the ledger keeps what it already counted.
    os.remove(os.path.join(claude, "one", "s1.jsonl"))
    out = run(vault, "usage", "--claude-dir", claude, "--days", "100000")
    assert "2 call(s) read now" in out and "2 day(s)" in out, out
    assert json.loads(note(vault, ".brain/usage.json")) == ledger


def test_next_view(vault):
    run(vault, "init")
    assert ".brain/" in note(vault, ".gitignore")
    drop(vault, "a.json", [rest_issue("ABC-1", "Has a ticket note", "In Progress", "indeterminate", ago(1))])
    run(vault, "ingest")
    out = run(vault, "next", "add", "abc-1", "Open", "the", "follow-up", "MR", "--after", "2999-01-01")
    assert "added to tickets/ABC-1.md: - [ ] Open the follow-up MR | after 2999-01-01" in out, out
    run(vault, "next", "add", "ABC-1", "Ask Sam about the flag")
    text = note(vault, "tickets/ABC-1.md")
    assert text.index(sb.END) < text.index("## Next") < text.index("- [ ] Open the") \
        < text.index("- [ ] Ask Sam") < text.index("## Notes"), text
    # A ticket with no note yet gets a stub; the mirror fills it in and keeps the line.
    run(vault, "next", "add", "ABC-9", "Re-land the migration", "--after", "the winter break")
    drop(vault, "b.json", [rest_issue("ABC-9", "Arrives later", "To Do", "new", ago(1))])
    run(vault, "ingest")
    assert "# ABC-9 Arrives later" in note(vault, "tickets/ABC-9.md")
    path = run(vault, "new", "effort", "Big move", "--kind", "migration").strip()
    with open(path, "a") as f:
        f.write("\n## Next\n\n- [x] Done already\n- [ ] Draft the cutover plan | after 2000-01-01\n\n## Log\n- [ ] not a next line\n")
    with open(os.path.join(vault, "mrs", "mr-app-5.md"), "w") as f:
        f.write("---\ntype: mr\ntitle: Needs me\nwho: me\nnext: review again\n---\n")
    with open(os.path.join(vault, "mrs", "mr-app-6.md"), "w") as f:
        f.write("---\ntype: mr\ntitle: Not mine\nwho: them\nnext: review\n---\n")
    out = run(vault, "next")
    assert "2 to do now, 2 not yet, 1 merge request(s) waiting on me" in out, out
    now_, rest = note(vault, "indexes/next.md").split("## Not yet")
    later, moves = rest.split("## Merge requests")
    assert "- Ask Sam about the flag - [[ABC-1]] Has a ticket note (In Progress)" in now_, now_
    assert "- Draft the cutover plan - [[big-move]] Big move (proposed); not before 2000-01-01" in now_, now_
    assert "not before 2999-01-01" in later and "after the winter break" in later, later
    assert "Arrives later (To Do)" in later, later
    assert "**review again**: [[mr-app-5]] Needs me" in moves and "mr-app-6" not in moves
    assert "Done already" not in now_ + later and "not a next line" not in now_ + later


def test_status_cards_and_pack(vault):
    run(vault, "init")
    path = run(vault, "new", "effort", "Move the queue", "--kind", "migration").strip()
    text = sb.read(path).replace("status: proposed", "status: blocked").replace("estimate:", "estimate: 3w")
    text = text.replace("## Summary\n", "## Summary\n\nHalf the consumers are on the new queue.\n")
    text = text.replace("## Waiting on\n", "## Waiting on\n\n"
                        "- [ ] Platform team | since 2026-11-01 | expected 2026-12-01 | a larger quota\n"
                        "- [ ] Sam | since 2026-12-20 | expected 2999-01-01 | sign-off on the cutover date\n"
                        "- [x] Security | since 2026-10-01 | resolved 2026-10-09 | review\n"
                        "- [ ] Vendor | a reply\n")
    text = text.replace("## Next\n", "## Next\n\n- [ ] Draft the cutover plan\n")
    text = text.replace("## Help wanted\n", "## Help wanted\n\nA nudge to the platform team.\n")
    with open(path, "w") as f:
        f.write(text)
    done = run(vault, "new", "effort", "Old spike", "--kind", "spike").strip()
    text = sb.read(done).replace("status: proposed", "status: done")
    with open(done, "w") as f:
        f.write(text)
    run(vault, "new", "effort", "Tidy the alerts")
    out = run(vault, "status", "migrations")
    for want in ["### [[move-the-queue]] Move the queue", "migration, blocked (estimate 3w)",
                 "Half the consumers are on the new queue.",
                 "- Platform team: a larger quota (since 2026-11-01, expected 2026-12-01) **overdue**",
                 "- Sam: sign-off on the cutover date (since 2026-12-20, expected 2999-01-01)",
                 "- Vendor: a reply (no date)", "- Draft the cutover plan", "A nudge to the platform team."]:
        assert want in out, (want, out)
    assert "Security" not in out and "Tidy" not in out and "Old spike" not in out, out
    assert "Old spike" in run(vault, "status", "old-spike")  # a finished one, when asked for by name
    out = run(vault, "sync")
    assert "status: 2 open effort(s), 3 blocker(s), 1 overdue" in out, out
    board = note(vault, "indexes/status.md")
    assert "## Migration (1)" in board and "## Project (1)" in board and "Old spike" not in board
    blockers = [x for x in note(vault, "indexes/blockers.md").splitlines() if x.startswith("- ")]
    assert [b.split(":")[0] for b in blockers] == ["- Platform team", "- Sam", "- Vendor"], blockers
    pack = note(vault, "indexes/brief-pack.md")
    version = pack.splitlines()[1]
    assert version.startswith("Version: ") and len(version) == 21, version
    for want in ["## Waiting on me", "- Draft the cutover plan - [[move-the-queue]]",
                 "## Blockers (waiting on others)", "## Status of efforts", "### Migration (1)",
                 "## Tickets (Jira mirror)"]:
        assert want in pack, (want, pack)
    assert pack.count("# Brief pack") == 1 and "type: index" not in pack
    run(vault, "sync")
    assert note(vault, "indexes/brief-pack.md").splitlines()[1] == version  # unchanged input, same version

    # Track record: finished efforts, estimate against actual.
    text = sb.read(done).replace("started:", "started: 2026-10-01").replace("finished:", "finished: 2026-10-29")
    text = text.replace("estimate:", "estimate: 2w") + "\n## Retrospective\n\nThe vendor sandbox was down for a week.\n"
    with open(done, "w") as f:
        f.write(text)
    # Link health: a broken link, a stale summary, an effort with no system.
    with open(path, "a") as f:
        f.write("\nSee [[no-such-note]] and [[ABC-404]].\n")
    meeting = run(vault, "new", "meeting", "Cutover sync").strip()
    text = sb.read(meeting).replace("efforts: []", "efforts: [move-the-queue]")
    with open(meeting, "w") as f:
        f.write(text)
    text = sb.read(path).replace("reviewed: " + sb.now().strftime("%Y-%m-%d"), "reviewed: 2026-01-01")
    with open(path, "w") as f:
        f.write(text)
    run(vault, "sync")
    record = note(vault, "indexes/track-record.md")
    assert "## Spike (1 finished; median 28 days, range 28-28)" in record, record
    assert "| [[old-spike]] Old spike | 14 | 28 | 2.0x | The vendor sandbox was down for a week. |" in record
    health = note(vault, "indexes/link-health.md")
    assert "efforts/move-the-queue.md -> [[no-such-note]]" in health, health
    assert "efforts/move-the-queue.md: Summary last confirmed 2026-01-01" in health, health
    assert "## Open efforts that name no system (2)" in health and "- ABC-404" in health, health
    assert "- efforts/tidy-the-alerts.md" in health.split("## Notes linked to nothing")[1], health


def slack_cache(path, rows):
    """A stand-in for the Slack client's cache: just the columns `brain asks` reads."""
    import sqlite3
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE users (id TEXT, name TEXT, display_name TEXT, is_bot INT);
        CREATE TABLE channels (id TEXT, name TEXT, type TEXT);
        CREATE TABLE messages (ts TEXT, channel_id TEXT, user_id TEXT, text TEXT, thread_ts TEXT,
                               is_deleted INT, subtype TEXT);
        INSERT INTO users VALUES ('U1', 'me', 'Me', 0), ('U2', 'pat', 'Pat', 0), ('U3', 'robot', 'Robot', 1);
        INSERT INTO channels VALUES ('D1', 'pat', 'dm'), ('C1', 'team', 'channel');
    """)
    con.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?, 0, '')", rows)
    con.commit()
    con.close()


def test_asks(vault):
    run(vault, "init")
    db = os.path.join(os.path.dirname(vault), "cache.db")
    t = lambda days, n=0: f"{(sb.now() - dt.timedelta(days=days)).timestamp() + n:.6f}"  # noqa: E731
    a, b, c, d = t(5), t(4), t(3), t(2)
    slack_cache(db, [
        (a, "D1", "U2", "can you review <https://git.example/x/-/merge_requests/4|my MR>?", ""),
        (t(5, 60), "D1", "U1", "done", ""),                       # my reply: the ask above is answered
        (b, "C1", "U2", "<@U1> how does the | importer pick a queue?", ""),
        (c, "C1", "U2", "the build is green", ""),                # no mention, not a DM
        (d, "C1", "U3", "<@U1> can you check this?", ""),         # a bot
        (t(1), "D1", "U2", "thanks, that works", ""),             # not an ask
    ])
    out = run(vault, "asks", "--slack-db", db, "--handles", "@me")
    assert "2 new" in out and "1 open" in out, out
    month = (sb.now() - dt.timedelta(days=5)).strftime("%Y-%m")
    files = sorted(os.listdir(os.path.join(vault, "requests")))
    text = "".join(note(vault, f"requests/{f}") for f in files)
    assert month + ".md" in files
    assert "| Pat | DM | review | answered | can you review my MR?" in text, text
    assert "| Pat | #team | explain | open | @Me how does the / importer pick a queue?" in text, text
    assert "Robot" not in text and "build is green" not in text
    opened = note(vault, "indexes/requests-open.md")
    assert "Pat in #team (explain)" in opened and "review" not in opened.split("\n\n")[-1]
    assert "| explain |" in note(vault, "indexes/request-patterns.md")

    # The owner closes one by hand and re-labels it; a second run keeps both
    # edits, adds only what is new, and notices a reply.
    path = [f for f in files if "| open |" in note(vault, f"requests/{f}")][0]
    edited = note(vault, f"requests/{path}").replace("| explain | open |", "| how-to | done |")
    with open(os.path.join(vault, "requests", path), "w") as fh:
        fh.write(edited)
    import sqlite3
    con = sqlite3.connect(db)
    e = t(0, -600)
    con.execute("INSERT INTO messages VALUES (?, 'D1', 'U2', 'could you grant me access to the board', '', 0, '')", (e,))
    con.commit()
    out = run(vault, "asks", "--slack-db", db, "--handles", "me")
    assert "1 new" in out, out
    text = "".join(note(vault, f"requests/{f}") for f in sorted(os.listdir(os.path.join(vault, "requests"))))
    assert "| how-to | done |" in text and text.count("<!-- ") == 3
    con.execute("INSERT INTO messages VALUES (?, 'D1', 'U1', 'granted', '', 0, '')", (t(0, -300),))
    con.commit()
    con.close()
    assert "1 now answered" in run(vault, "asks", "--slack-db", db, "--handles", "me")
    assert "- none" in note(vault, "indexes/requests-open.md")
    # Without the cache the views are still rebuilt from the notes.
    assert "no Slack cache" in run(vault, "asks")
    run(vault, "pack")
    assert "Asked of me in Slack" in note(vault, "indexes/brief-pack.md")


def test_proposals_and_questions(vault):
    run(vault, "init")
    os.makedirs(os.path.join(vault, "inbox", "jira"), exist_ok=True)
    drop(vault, "a.json", [
        {"key": "ABC-1", "summary": "Shipped, never closed", "status": "In Progress"},
        {"key": "ABC-2", "summary": "Closed too early", "status": "Done"},
        {"key": "ABC-3", "summary": "Half way", "status": "In Progress"},
    ])
    run(vault, "ingest")
    for name, state, tickets in (("mr-app-1", "merged", "ABC-1"), ("mr-app-2", "opened", "ABC-2"),
                                 ("mr-app-3", "merged", "ABC-3"), ("mr-app-4", "opened", "ABC-3")):
        with open(os.path.join(vault, "mrs", name + ".md"), "w") as fh:
            fh.write(f"---\ntype: mr\ntitle: {name}\nrole: author\nstate: {state}\ntickets: [{tickets}]\n---\n")
    assert "1 proposal(s), 1 question(s)" in run(vault, "proposals")
    proposals, questions = note(vault, "indexes/proposals.md"), note(vault, "indexes/questions.md")
    assert "Move [[ABC-1]] from In Progress to Done?" in proposals and "[[mr-app-1]]" in proposals
    assert "ABC-3" not in proposals + questions       # one merged, one still open: nothing to say
    assert "[[ABC-2]] is Done in Jira, but [[mr-app-2]] is still open" in questions


def test_guide_is_the_code(vault):
    # Every command is documented and every documented command exists:
    # `main` refuses to run otherwise, so this passing means the two agree.
    guide = run(vault, "guide")
    for name, (_args, does, _when, _runs) in sb.COMMANDS.items():
        assert f"`brain {name}" in guide and does in guide, name
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.suppress(SystemExit):
            sb.main([name, "--help"])
        assert does[:30].lower() in out.getvalue().lower().replace("\n", " "), name
    for name, (what, by) in sb.VIEWS.items():
        assert f"`{name}`" in guide and what in guide and by in sb.COMMANDS, name
    assert run(vault, "guide", "--skill").startswith("---\nname: second-brain\n")
    # The vault's own guide carries the same text, and owner text around it survives.
    run(vault, "init")
    path = os.path.join(vault, "AGENTS.md")
    text = note(vault, "AGENTS.md")
    assert guide in text
    with open(path, "w") as fh:
        fh.write("Mine, above.\n\n" + text.replace("| `brain mrs` |", "| `brain stale` |") + "\nMine, below.\n")
    run(vault, "init")
    text = note(vault, "AGENTS.md")
    assert text.startswith("Mine, above.") and text.rstrip().endswith("Mine, below.")
    assert guide in text and "brain stale" not in text and text.count(sb.GUIDE_START) == 1


def test_archive_then_delete(vault):
    if not shutil.which("git"):
        print("  (git not on PATH: archive test skipped)")
        return
    run(vault, "init")
    roots = os.path.join(os.path.dirname(vault), "src")
    repo, remote = os.path.join(roots, "group", "app"), os.path.join(roots, "remote.git")
    os.makedirs(repo)
    git(roots, "init", "-q", "--bare", remote)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    git(repo, "remote", "add", "origin", remote)
    for branch in ("abc-1-old", "abc-2-open"):
        git(repo, "checkout", "-q", "-b", branch, "main")
        git(repo, "commit", "-q", "--allow-empty", "-m", branch)
    def gout(where, *args):
        return subprocess.run(["git", "-C", where, *args], capture_output=True, text=True).stdout.strip()

    sha = gout(repo, "rev-parse", "abc-1-old")

    branches = lambda: gout(repo, "branch", "--format=%(refname:short)").split()  # noqa: E731
    # Without --yes nothing happens; a checked-out, long-lived or unknown branch is refused.
    assert "would push" in run(vault, "archive", "--roots", roots, "abc-1-old")
    assert "abc-1-old" in branches() and not gout(remote, "branch", "--list", "archive/*")
    with contextlib.suppress(SystemExit):
        run(vault, "archive", "--roots", roots, "--yes", "abc-2-open", "main", "nope")
    assert set(branches()) == {"main", "abc-1-old", "abc-2-open"}
    # With --yes: on the remote under archive/, same commit, gone locally.
    out = run(vault, "archive", "--roots", roots, "--yes", "abc-1-old")
    assert "archived on origin as archive/abc-1-old" in out and "git fetch origin archive/abc-1-old:abc-1-old" in out, out
    assert gout(remote, "rev-parse", "archive/abc-1-old") == sha and "abc-1-old" not in branches()
    # A remote that cannot be reached: the branch stays.
    git(repo, "checkout", "-q", "main")
    git(repo, "remote", "set-url", "origin", os.path.join(roots, "gone.git"))
    with contextlib.suppress(SystemExit):
        run(vault, "archive", "--roots", roots, "--yes", "abc-2-open")
    assert "abc-2-open" in branches()


def test_sync_runs_everything(vault):
    os.makedirs(os.path.join(vault, "inbox", "jira"))
    drop(vault, "a.json", [{"key": "ABC-1", "summary": "First", "status": "Open"}])
    out = run(vault, "sync")
    assert "1 ticket(s) written" in out and "index: 1 note(s)" in out, out
    assert os.path.exists(os.path.join(vault, ".brain", "index.sqlite"))
    assert "index: 1 note(s), 0 updated" in run(vault, "sync")


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    seen = set()
    for test in tests:
        with tempfile.TemporaryDirectory() as tmp:
            test(os.path.join(tmp, "vault"))
            # Whatever a test made the scripts write under indexes/ must be a documented view.
            made = os.path.join(tmp, "vault", "indexes")
            extra = set(os.listdir(made) if os.path.isdir(made) else []) - set(sb.VIEWS)
            assert not extra, f"{test.__name__}: undocumented view(s) {sorted(extra)}"
            seen.update(os.listdir(made) if os.path.isdir(made) else [])
        print("ok  ", test.__name__)
    assert seen == set(sb.VIEWS), f"documented but never written: {sorted(set(sb.VIEWS) - seen)}"
    print(f"{len(tests)} passed")
