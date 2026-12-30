"""brain - a plain-markdown work notebook ("second brain") kept by scripts.

The vault is a folder of markdown notes with YAML frontmatter. Obsidian (or
any editor) is only a viewer; nothing here needs it, and nothing here calls a
language model. A model is involved in exactly one place: a small "courier"
job that copies changed Jira issues into <vault>/inbox/jira/ as JSON through
whatever connector it has. Everything after that is this script.

Every command and generated view is described once, in COMMANDS and VIEWS
near the end of this file; `brain guide` prints them, and the same text is
kept in the vault's AGENTS.md.

The vault is --dir or $BRAIN_DIR. Git roots for `drift` are --roots or
$BRAIN_GIT_ROOTS (colon-separated). Only the standard library is used.

Ticket notes: Jira is the source of truth. `ingest` owns the frontmatter keys
in TICKET_KEYS and the text between the two brain:jira markers, and rewrites
them on every sync. Every other frontmatter line and everything outside the
markers belongs to the owner and is never touched.
"""
import argparse
import datetime as dt
import json
import os
import re
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

# The vault's layout and fields are specified in its own SCHEMA.md.
DIRS = [
    "inbox/jira", "tickets", "mrs", "efforts", "systems", "people", "meetings",
    "decisions", "incidents", "requests", "flows", "daily", "agents", "templates", "indexes",
]
NOTE_TYPES = {
    "effort": "efforts", "system": "systems", "person": "people",
    "meeting": "meetings", "decision": "decisions", "incident": "incidents", "flow": "flows",
}
EFFORT_KINDS = ("project", "migration", "spike", "guild", "initiative")
DATED_TYPES = ("meeting", "decision", "incident")
# Never indexed: raw input, generated lists, prompts, and tool folders.
NO_INDEX = {"inbox", "indexes", "agents", "templates", ".brain", ".obsidian", ".git", ".trash"}
KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,9}-\d+)\b")
START = "<!-- brain:jira:start -->"
END = "<!-- brain:jira:end -->"
TICKET_KEYS = [
    "type", "ticket", "title", "status", "status_category", "issue_type",
    "priority", "assignee", "parent", "labels", "url", "created", "updated",
]
STOPWORDS = set(
    "the and for with that this from have not are was but you our out get how why what "
    "when where who can does did will has had into about any all".split()
)


# ---------------------------------------------------------------- utilities

def now():
    return dt.datetime.now().astimezone()


TS_RE = re.compile(
    r"(\d{4})-(\d\d)-(\d\d)(?:[T ](\d\d):(\d\d)(?::(\d\d))?(?:\.\d+)?\s*(Z|[+-]\d\d:?\d\d)?)?"
)


def parse_ts(value):
    """Jira/ISO timestamp -> aware datetime, or None. No zone means local."""
    m = TS_RE.match(str(value or "").strip())
    if not m:
        return None
    y, mo, d, h, mi, s, tz = m.groups()
    t = dt.datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(s or 0))
    if tz in (None, ""):
        return t.astimezone()
    if tz == "Z":
        return t.replace(tzinfo=dt.timezone.utc)
    sign = 1 if tz[0] == "+" else -1
    digits = tz[1:].replace(":", "")
    offset = dt.timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    return t.replace(tzinfo=dt.timezone(sign * offset))


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def write_if_changed(path, text):
    """Atomic write; leaves the file (and its mtime) alone when unchanged."""
    if os.path.exists(path) and read(path) == text:
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    return True


# -------------------------------------------------------------- frontmatter

FM_KEY = re.compile(r"^([A-Za-z_][\w-]*):\s*(.*)$")
PLAIN = re.compile(r"^[A-Za-z0-9][\w./@+ -]*$")
RESERVED = re.compile(r"^(true|false|null|yes|no|on|off|~|[\d.eE+-]+)$", re.I)


def split_note(text):
    """-> (frontmatter lines, body)."""
    if text.startswith("---\n"):
        end = text.find("\n---\n", 3)
        if end != -1:
            return text[4:end].split("\n"), text[end + 5:]
        if text.rstrip("\n").endswith("\n---"):
            return text.rstrip("\n")[4:-4].split("\n"), ""
    return [], text


def _unquote(value):
    value = value.strip()
    if value.startswith('"'):
        try:
            return json.loads(value)
        except ValueError:
            return value.strip('"')
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1]
    if value.startswith("[") and value.endswith("]"):
        try:
            return [str(x) for x in json.loads(value)]
        except ValueError:
            return [_unquote(x) for x in value[1:-1].split(",") if x.strip()]
    return value


def fm_dict(lines):
    out, key = {}, None
    for line in lines:
        m = FM_KEY.match(line)
        if m:
            key = m.group(1)
            out[key] = _unquote(m.group(2))
        elif key and line.strip().startswith("- "):
            if not isinstance(out[key], list):
                out[key] = []
            out[key].append(_unquote(line.strip()[2:]))
    return out


def fm_value(value):
    if isinstance(value, list):
        return "[" + ", ".join(json.dumps(str(x), ensure_ascii=False) for x in value) + "]"
    s = str(value)
    if PLAIN.match(s) and not RESERVED.match(s) and s == s.strip():
        return s
    return json.dumps(s, ensure_ascii=False)


def merge_frontmatter(existing, owned, owned_keys):
    """Generated keys first; the owner's other lines kept verbatim after them."""
    lines = [f"{k}: {fm_value(v)}" for k, v in owned.items() if v not in (None, "", [])]
    keep = False
    for line in existing:
        m = FM_KEY.match(line)
        if m:
            keep = m.group(1) not in owned_keys
        if keep and line.strip():
            lines.append(line)
    return lines


def render(fm_lines, body):
    return "---\n" + "\n".join(fm_lines) + "\n---\n" + body


# --------------------------------------------------------------------- init

VAULT_GUIDE = """\
# Work notebook: guide for agents and people

Plain markdown with YAML frontmatter, kept current by scripts. `SCHEMA.md` is
the specification: what each folder holds, the fields, and the fixed line
formats. Write anything of your own above or below the generated section.

In ticket, merge-request and daily notes, the generated frontmatter keys and
the text between the `brain:` markers are rewritten on every sync; write below
the end marker. Link by name: `[[ABC-123]]`, `[[some-effort]]`.
"""

CONTEXT_FETCHER = """\
---
type: agent-card
title: Context fetcher
---
# Context fetcher

You gather background for one task from this notebook and return it. You do
not solve the task.

1. Run `brain context "<the task, including any ticket keys>"`.
2. If the pack names notes it left out that are plainly needed, read those
   files, and only those.
3. Return, in under 400 words: what the task touches, earlier decisions and
   their reasons, people involved, related tickets and notes (by name), and
   anything that contradicts the task as stated. Quote paths so the caller can
   open them. Say plainly when the notebook has nothing relevant.
"""

TEMPLATES = {
    "effort": "## Summary\n\n## Waiting on\n\n## Next\n\n## Help wanted\n\n## Log\n\n- {{date}}: started this note\n",
    "system": "## Summary\n\n## How it fails\n\n## Common questions and lookups\n\n## Related\n",
    "person": "## Summary\n",
    "meeting": "## Decided\n\n## Asked of me\n\n## Notes\n",
    "decision": "## Context\n\n## Decision\n\n## Alternatives considered\n\n## Consequences\n",
    "incident": "## Summary\n\n## What happened\n\n## What we did\n",
    "flow": "## Summary\n\n## Before merging\n\n## After merging\n\n## Rules\n",
}
SPIKE_SECTIONS = "## Question\n\n## Finding\n\n## Recommendation\n\n## Unknowns\n\n"


def inbox_readme(vault):
    return f"""\
# Inbox contract

Anything may drop files here; `brain ingest` turns them into notes and moves
each processed file to `inbox/processed/` (unreadable ones to `inbox/failed/`).
This file is rewritten by `brain init`.

## inbox/jira/*.json

One JSON document per file, any file name: a list of issues, or an object with
an `issues` list. An issue is either what the Jira REST API or a Jira connector
returns (`key` plus a `fields` object) or a flat object. Fields read, all but
`key` optional: `summary`, `status` (+ `statusCategory`), `issuetype`,
`priority`, `assignee`, `parent`, `labels`, `created`, `updated`,
`issuelinks`, `description`, `url`.

`inbox/jira.cursor.json` is written after each ingest. Its `jql` value is the
clause for "changed since the last sync" (it overlaps by a day on purpose;
re-sending an issue is harmless).

## Courier prompt

The job that fills this folder needs no judgment, so run it on the cheapest
model, with this prompt and nothing else:

> Read `{vault}/inbox/jira.cursor.json` and take its `jql` value (if the file
> is missing use `updated >= -14d`). Search Jira for
> `assignee = currentUser() AND <that clause> ORDER BY updated ASC`, asking
> only for the fields key, summary, status, issuetype, priority, assignee,
> parent, labels, created, updated, issuelinks and description. Write the
> result, unchanged, as JSON to `{vault}/inbox/jira/<YYYYMMDD-HHMMSS>.json`.
> If there are more pages, write one file per page. Do not summarise, analyse
> or comment. Reply with only the number of issues written.
"""


def cmd_init(vault, quiet=False):
    for d in DIRS:
        os.makedirs(os.path.join(vault, d), exist_ok=True)
    made = []
    once = {"agents/context-fetcher.md": CONTEXT_FETCHER}
    for name, text in TEMPLATES.items():
        once[f"templates/{name}.md"] = "# {{title}}\n\n" + text
    once[CONFIG_NAME] = CONFIG_TEMPLATE
    once[".gitignore"] = GITIGNORE
    for rel, text in once.items():
        path = os.path.join(vault, rel)
        if not os.path.exists(path):
            write_if_changed(path, text)
            made.append(rel)
    if write_if_changed(os.path.join(vault, "inbox/README.md"), inbox_readme(vault)):
        made.append("inbox/README.md")
    if write_guide_block(vault):
        made.append("AGENTS.md")
    if not quiet:
        print(f"vault ready at {vault}" + (f" (wrote {', '.join(made)})" if made else ""))


# ------------------------------------------------------------------- ingest

def _name(value):
    if isinstance(value, dict):
        for k in ("name", "displayName", "key", "value"):
            if value.get(k):
                return str(value[k])
        return None
    return str(value) if value not in (None, "") else None


def _category(status_obj, status_name, explicit=None):
    raw = explicit
    if not raw and isinstance(status_obj, dict):
        cat = status_obj.get("statusCategory")
        raw = (cat.get("key") or cat.get("name")) if isinstance(cat, dict) else cat
    raw = str(raw or "").lower().replace("_", " ").replace("-", " ")
    if raw in ("done", "complete"):
        return "done"
    if raw in ("indeterminate", "in progress"):
        return "in-progress"
    if raw in ("new", "to do", "todo"):
        return "todo"
    name = str(status_name or "").lower()
    if re.search(r"done|closed|resolved|released|complete|won't|wont|cancel|deployed", name):
        return "done"
    if re.search(r"to ?do|backlog|open|ready|new|selected|triage", name):
        return "todo"
    return "in-progress"


def _adf_text(node):
    """Flatten an Atlassian Document Format tree to text."""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(_adf_text(n) for n in node)
    if isinstance(node, dict):
        text = node.get("text") or ""
        inner = _adf_text(node.get("content") or [])
        block = node.get("type") in ("paragraph", "heading", "listItem", "codeBlock", "blockquote")
        return text + inner + ("\n" if block else "")
    return ""


def _links(raw):
    out = []
    for link in raw or []:
        if isinstance(link, str):
            out.append(("relates to", link))
            continue
        if not isinstance(link, dict):
            continue
        kind = link.get("type")
        for side, word in (("outwardIssue", "outward"), ("inwardIssue", "inward")):
            other = link.get(side)
            if isinstance(other, dict) and other.get("key"):
                label = kind.get(word) if isinstance(kind, dict) else kind
                out.append((str(label or "relates to"), str(other["key"])))
        if link.get("key"):
            out.append((str(_name(kind) or "relates to"), str(link["key"])))
    return out


def normalize_issue(raw):
    """Jira REST / connector / flat issue -> flat dict, or None without a key."""
    if not isinstance(raw, dict) or not raw.get("key"):
        return None
    f = raw.get("fields") if isinstance(raw.get("fields"), dict) else {}

    def get(*names):
        for n in names:
            for src in (raw, f):
                if src.get(n) not in (None, "", []):
                    return src[n]
        return None

    status = get("status")
    parent = get("parent")
    desc = get("description")
    return {
        "key": str(raw["key"]).upper(),
        "summary": str(get("summary", "title") or "").strip(),
        "status": _name(status),
        "status_category": _category(status, _name(status), raw.get("status_category")),
        "issue_type": _name(get("issuetype", "issue_type", "type")),
        "priority": _name(get("priority")),
        "assignee": _name(get("assignee")),
        "parent": (_name(parent) or "").upper() or None,
        "labels": [str(x) for x in (get("labels") or [])],
        "url": get("url", "webUrl"),
        "created": get("created"),
        "updated": get("updated"),
        "links": _links(get("issuelinks", "links")),
        "description": _adf_text(desc).strip() if desc else "",
    }


def ticket_block(issue, desc_chars):
    def cell(v):
        return str(v or "-").replace("|", "\\|")

    lines = [
        START,
        "<!-- Generated from Jira on every sync. Write below the end marker. -->",
        f"# {issue['key']} {issue['summary']}",
        "",
        "| Status | Type | Priority | Assignee | Updated |",
        "|---|---|---|---|---|",
        "| " + " | ".join(cell(issue[k]) for k in ("status", "issue_type", "priority", "assignee"))
        + f" | {cell(str(issue['updated'] or '')[:16])} |",
    ]
    if issue["parent"]:
        lines += ["", f"Parent: [[{issue['parent']}]]"]
    if issue["links"]:
        lines += ["", "Links: " + ", ".join(f"{kind} [[{key}]]" for kind, key in issue["links"])]
    if issue["url"]:
        lines += ["", f"Jira: {issue['url']}"]
    desc = issue["description"].replace("brain:jira:", "brain-jira-")
    if desc and desc_chars > 0:
        if len(desc) > desc_chars:
            desc = desc[:desc_chars].rstrip() + " [...]"
        lines += ["", "## Description (from Jira)", "", desc]
    lines.append(END)
    return "\n".join(lines)


def write_ticket(vault, issue, desc_chars):
    path = os.path.join(vault, "tickets", issue["key"] + ".md")
    fm_lines, body = split_note(read(path)) if os.path.exists(path) else ([], "")
    old = fm_dict(fm_lines)
    was, new = parse_ts(old.get("updated")), parse_ts(issue["updated"])
    if was and new and new < was:
        return "older"
    owned = {k: issue.get(k) for k in TICKET_KEYS}
    owned.update(type="ticket", ticket=issue["key"], title=issue["summary"])
    block = ticket_block(issue, desc_chars)
    s, e = body.find(START), body.find(END)
    if s != -1 and e > s:
        body = body[:s] + block + body[e + len(END):]
    elif body.strip():
        body = block + "\n\n" + body.lstrip("\n")
    else:
        body = block + "\n\n## Notes\n\n"
    text = render(merge_frontmatter(fm_lines, owned, set(TICKET_KEYS)), body)
    return "written" if write_if_changed(path, text) else "same"


def _move(src, dest_dir, prefix):
    os.makedirs(dest_dir, exist_ok=True)
    os.replace(src, os.path.join(dest_dir, f"{prefix}-{os.path.basename(src)}"))


def load_tickets(vault):
    out = {}
    folder = os.path.join(vault, "tickets")
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if name.endswith(".md"):
            fm = fm_dict(split_note(read(os.path.join(folder, name)))[0])
            if fm.get("ticket"):
                out[fm["ticket"]] = fm
    return out


def write_ticket_index(vault, tickets, done_days=14):
    groups = {"in-progress": [], "todo": [], "done": []}
    cutoff = now() - dt.timedelta(days=done_days)
    for key, fm in tickets.items():
        cat = fm.get("status_category", "in-progress")
        ts = parse_ts(fm.get("updated"))
        if cat == "done" and ts and ts < cutoff:
            continue
        groups.setdefault(cat, []).append((ts or cutoff, key, fm))
    lines = ["---", "type: index", "title: Tickets", "---", "# Tickets", "",
             "Generated by `brain`; do not edit."]
    titles = (("in-progress", "In progress"), ("todo", "To do"),
              ("done", f"Done in the last {done_days} days"))
    for cat, title in titles:
        lines += ["", f"## {title}", ""]
        rows = sorted(groups.get(cat, []), key=lambda r: r[0], reverse=True)
        lines += [
            f"- [[{key}]] {fm.get('title', '')} ({fm.get('status', '?')}, {str(fm.get('updated', ''))[:10]})"
            for _, key, fm in rows
        ] or ["- none"]
    write_if_changed(os.path.join(vault, "indexes", "tickets.md"), "\n".join(lines) + "\n")


def cmd_ingest(vault, desc_chars=4000, keep_days=14):
    inbox = os.path.join(vault, "inbox", "jira")
    os.makedirs(inbox, exist_ok=True)
    stamp = now().strftime("%Y%m%d-%H%M%S")
    counts = {"written": 0, "same": 0, "older": 0, "files": 0, "failed": 0}
    newest = None
    for name in sorted(os.listdir(inbox)):
        src = os.path.join(inbox, name)
        if not name.endswith(".json") or not os.path.isfile(src):
            continue
        try:
            data = json.loads(read(src))
            if isinstance(data, dict):
                data = data["issues"] if isinstance(data.get("issues"), list) else [data]
            issues = [i for i in (normalize_issue(r) for r in data) if i]
            if not isinstance(data, list) or (data and not issues):
                raise ValueError("no issues with a key")
        except (ValueError, KeyError, TypeError) as err:
            print(f"ingest: {name}: {err}; moved to inbox/failed", file=sys.stderr)
            _move(src, os.path.join(vault, "inbox", "failed"), stamp)
            counts["failed"] += 1
            continue
        for issue in issues:
            counts[write_ticket(vault, issue, desc_chars)] += 1
            ts = parse_ts(issue["updated"])
            if ts and (newest is None or ts > newest):
                newest = ts
        _move(src, os.path.join(vault, "inbox", "processed", "jira"), stamp)
        counts["files"] += 1

    cursor_path = os.path.join(vault, "inbox", "jira.cursor.json")
    if newest:
        if os.path.exists(cursor_path):
            try:
                prev = parse_ts(json.loads(read(cursor_path)).get("last_updated"))
                newest = max(newest, prev) if prev else newest
            except ValueError:
                pass
        since = (newest - dt.timedelta(days=1)).strftime("%Y-%m-%d")
        write_if_changed(cursor_path, json.dumps({
            "last_updated": newest.isoformat(),
            "jql": f'updated >= "{since}"',
        }, indent=2) + "\n")

    # Processed input is only kept to debug a bad sync.
    done = os.path.join(vault, "inbox", "processed", "jira")
    limit = now().timestamp() - keep_days * 86400
    for name in os.listdir(done) if os.path.isdir(done) else []:
        path = os.path.join(done, name)
        if os.path.getmtime(path) < limit:
            os.remove(path)

    write_ticket_index(vault, load_tickets(vault))
    print("ingest: {files} file(s), {written} ticket(s) written, {same} unchanged, "
          "{older} older than the mirror, {failed} unreadable".format(**counts))
    return counts


# -------------------------------------------------------------------- drift

def _git(gitdir, *args):
    """Run git against a git directory (a repository's own .git, or a
    submodule's under .git/modules)."""
    try:
        r = subprocess.run(["git", "--git-dir", gitdir, *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def find_repos(roots, depth=3):
    repos = []

    def walk(path, left):
        if os.path.exists(os.path.join(path, ".git")):
            repos.append(path)
            return
        if left == 0:
            return
        try:
            entries = sorted(os.scandir(path), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            if entry.is_dir(follow_symlinks=False) and not entry.name.startswith("."):
                walk(entry.path, left - 1)

    for root in roots:
        if os.path.isdir(root):
            walk(root, depth)
    return repos


def git_dirs(roots, worktrees=False):
    """-> [(label, gitdir)] for every repository under the roots and, inside
    each, its submodules (their git directories live under .git/modules, where
    a clone nested as a submodule keeps its branches and worktrees). With
    `worktrees`, also each worktree's own directory, which holds its HEAD log."""
    out = []
    for repo in find_repos(roots):
        top = os.path.join(repo, ".git")
        if not os.path.isdir(top):
            continue  # a worktree or submodule checkout: its data is in the main .git
        stack = [(os.path.basename(repo), top)]
        while stack:
            label, gitdir = stack.pop()
            out.append((label, gitdir))
            subs = [("modules", "{}/{}")] + ([("worktrees", "{} (worktree {})")] if worktrees else [])
            for sub, fmt in subs:
                base = os.path.join(gitdir, sub)
                for child in sorted(os.listdir(base)) if os.path.isdir(base) else []:
                    path = os.path.join(base, child)
                    if os.path.isdir(path):
                        stack.append((fmt.format(label, child), path))
    return sorted(out)


def _default_branch(gitdir):
    head = _git(gitdir, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    for cand in [head, "origin/main", "origin/master", "main", "master"]:
        if cand and _git(gitdir, "rev-parse", "--verify", "--quiet", cand) is not None:
            return cand
    return None


def scan_all_branches(roots):
    """Every local branch except each repository's default one.

    Reads local refs only (no fetch), so "merged" means merged as far as this
    clone knows; a squash merge shows up as a deleted upstream ("gone"), or not
    at all until the next fetch --prune. A branch with no commits of its own
    counts as merged only if it has an upstream; otherwise it is new.
    """
    found = []
    for label, repo in git_dirs(roots):
        base = _default_branch(repo)
        # Which folder has each branch checked out (the main one or a worktree).
        where = {}
        heads = [(os.path.join(repo, "HEAD"), None)]
        trees = os.path.join(repo, "worktrees")
        for name in sorted(os.listdir(trees)) if os.path.isdir(trees) else []:
            heads.append((os.path.join(trees, name, "HEAD"), os.path.join(trees, name, "gitdir")))
        for head_file, pointer in heads:
            try:
                head = read(head_file).strip()
                folder = os.path.dirname(read(pointer).strip()) if pointer else "(main checkout)"
            except OSError:
                continue
            if head.startswith("ref: refs/heads/"):
                where[head[16:]] = _short_path(folder)
        refs = _git(repo, "for-each-ref",
                    "--format=%(refname:short)%09%(committerdate:unix)%09%(upstream:short)%09%(upstream:track)",
                    "refs/heads") or ""
        for line in refs.splitlines():
            parts = line.split("\t")
            if base in (parts[0], "origin/" + parts[0]):
                continue
            parts += [""] * (4 - len(parts))
            ahead = _git(repo, "rev-list", "--count", f"{base}..{parts[0]}") if base else None
            if "gone" in parts[3]:
                state = "gone"
            elif ahead == "0":
                # Nothing of its own: merged if it was ever pushed, else just created.
                state = "merged" if parts[2] else "new"
            else:
                state = "open"
            # A squash merge leaves the commits out of the default branch but
            # puts their changes in. Two ways to see that: merging the branch
            # would change nothing (git 2.38 or later), or every commit has an
            # equivalent patch there already (`git cherry`).
            absorbed = None
            if base and state in ("open", "gone"):
                merged_tree = _git(repo, "merge-tree", "--write-tree", base, parts[0])
                base_tree = _git(repo, "rev-parse", base + "^{tree}")
                if merged_tree and base_tree:
                    absorbed = merged_tree.splitlines()[0] == base_tree
                if not absorbed:
                    cherry = _git(repo, "cherry", base, parts[0])
                    if cherry:
                        absorbed = all(line.startswith("-") for line in cherry.splitlines())
            # What deleting the local branch would lose: nothing if the remote
            # branch has every commit.
            m = re.search(r"ahead (\d+)", parts[3])
            if not parts[2] or "gone" in parts[3]:
                unpushed = None  # no remote branch to compare with
            else:
                unpushed = int(m.group(1)) if m else 0
            found.append({
                "absorbed": absorbed, "unpushed": unpushed,
                "repo": label, "branch": parts[0], "state": state,
                "keys": sorted(set(KEY_RE.findall(parts[0].upper()))),
                # Without a default branch to compare with, assume it has work on it.
                "ahead": int(ahead) if ahead is not None else 1,
                "last": dt.datetime.fromtimestamp(int(parts[1] or 0), dt.timezone.utc),
                "worktree": where.get(parts[0]),
            })
    return found


def scan_branches(roots, branches=None):
    """-> {ticket key: [branch info]} for branches named after a ticket."""
    found = {}
    for info in scan_all_branches(roots) if branches is None else branches:
        for key in info["keys"]:
            found.setdefault(key, []).append(info)
    return found


LONG_LIVED = re.compile(r"^(main|master|develop|development|staging|stage|qa|production|prod|release([/-].*)?)$")


def _dirty(folder):
    """True if a worktree has uncommitted changes, None if that cannot be told."""
    if not folder or folder.startswith("("):
        return None
    try:
        r = subprocess.run(["git", "-C", os.path.expanduser(os.path.join("~", folder)), "status", "--porcelain"],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return bool(r.stdout.strip()) if r.returncode == 0 else None


def cmd_branches(vault, roots, stale_days=60, branches=None):
    """indexes/branches.md: local branches and worktrees that look finished or
    abandoned, with the evidence. A report only: nothing is ever deleted.

    Finished (first match):
      1. its own merge request is merged
      2. its commits are in the default branch
      3. its changes are in the default branch (a squash merge)
      4. its ticket is Done and another merge request for that ticket merged
      5. the remote branch was deleted and its ticket is Done
      6. it never had a commit of its own, was never pushed, and is old
    Worth a look: the remote branch was deleted with work not in the default
    branch; its merge request was closed unmerged; its ticket is Done with
    work unmerged; no commit for a long time and no open merge request.
    Each of those says whether the remote still has the work: a branch whose
    every commit is on the remote can be deleted locally without losing anything.
    Never listed: long-lived branches, and branches with an open merge request.
    A finished branch whose worktree has uncommitted changes is moved to
    "worth a look".
    """
    branches = scan_all_branches(roots) if branches is None else branches
    tickets = load_tickets(vault)
    flows = {f["qa_branch"] for f in load_flows(vault) if f["qa_branch"]}
    # GitLab knows what local git cannot: which merge request a branch became.
    mrs, merged_for = {}, {}
    folder = os.path.join(vault, "mrs")
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if not name.endswith(".md"):
            continue
        fm = fm_dict(split_note(read(os.path.join(folder, name)))[0])
        if fm.get("role") != "author":
            continue
        if fm.get("source_branch"):
            key = (str(fm.get("project", "")).split("/")[-1], fm["source_branch"])
            if key not in mrs or fm.get("state") == "opened":
                mrs[key] = (name[:-3], fm.get("state"))
        if fm.get("state") == "merged":
            for ticket in fm.get("tickets") if isinstance(fm.get("tickets"), list) else []:
                merged_for.setdefault(ticket, name[:-3])
    t = now()
    safe, look = [], []
    for b in branches:
        if LONG_LIVED.match(b["branch"]) or b["branch"] in flows:
            continue
        mr_name, mr_state = mrs.get((re.split(r"[/ ]", b["repo"])[-1], b["branch"]), (None, None))
        done = [k for k in b["keys"] if tickets.get(k, {}).get("status_category") == "done"]
        other = next((merged_for[k] for k in done if k in merged_for and merged_for[k] != mr_name), None)
        age = (t - b["last"]).days
        if b["unpushed"] == 0:
            only_copy = "; everything is on the remote, so deleting the local copy loses nothing"
        elif b["unpushed"]:
            only_copy = f"; {b['unpushed']} commit(s) are not on the remote"
        else:
            only_copy = "; no remote branch, so this is the only copy"
        if mr_state == "opened":
            continue
        if mr_state == "merged":
            target, why = safe, f"its merge request is merged ([[{mr_name}]])"
        elif b["state"] == "merged":
            target, why = safe, "its commits are in the default branch"
        elif b.get("absorbed"):
            target, why = safe, "its changes are in the default branch (squash-merged)"
        elif other:
            target, why = safe, f"{done[0]} is Done and another merge request for it merged ([[{other}]])"
        elif b["state"] == "gone" and done:
            target, why = safe, f"remote branch deleted and {done[0]} is Done"
        elif b["state"] == "new" and age > stale_days:
            target, why = safe, f"never had a commit of its own, never pushed, {age} days old"
        elif mr_state == "closed":
            target, why = look, f"its merge request was closed without merging ([[{mr_name}]])"
        elif b["state"] == "gone":
            target, why = look, (f"remote branch deleted, but {b['ahead']} commit(s) of work "
                                 "are not in the default branch; this is the only copy")
        elif done:
            target, why = look, f"{done[0]} is Done, but {b['ahead']} commit(s) are not merged{only_copy}"
        elif b["state"] == "open" and age > stale_days:
            target, why = look, f"no commit for {age} days and no open merge request{only_copy}"
        else:
            continue
        held = f"; checked out in `{b['worktree']}`" if b["worktree"] else ""
        if target is safe and _dirty(b["worktree"]):
            target, held = look, held + " with uncommitted changes"
        keys = " ".join(f"[[{k}]]" for k in b["keys"])
        target.append((b["repo"], b["last"],
                       f"- {b['repo']}: `{b['branch']}` {keys} - {why}; last commit "
                       f"{b['last'].astimezone().strftime('%Y-%m-%d')}{held}"))
    lines = ["---", "type: index", "title: Branches to clean up", "---", "# Branches to clean up", "",
             "Generated by `brain branches` from local git, the merge-request mirror and the Jira",
             "mirror; do not edit. Nothing is deleted for you. Local refs are not fetched, so run",
             "`git fetch --prune` first if this looks out of date. A branch checked out in a",
             "worktree needs `git worktree remove <folder>` before it can be deleted."]
    for title, rows in (("Finished: safe to delete", safe), ("Worth a look", look)):
        lines += ["", f"## {title} ({len(rows)})", ""] + ([r[2] for r in sorted(rows, key=lambda r: (r[0], r[1]))] or ["- none"])
    write_if_changed(os.path.join(vault, "indexes", "branches.md"), "\n".join(lines) + "\n")
    print(f"branches: {len(safe)} finished, {len(look)} worth a look, of {len(branches)} local branch(es)")
    return safe, look


def cmd_drift(vault, roots, stale_days=7, branches=None):
    tickets = load_tickets(vault)
    branches = scan_branches(roots, branches)
    t = now()
    stale = dt.timedelta(days=stale_days)
    findings = []

    def where(infos):
        return ", ".join(f"`{i['branch']}` in {i['repo']}" for i in infos)

    for key, fm in sorted(tickets.items()):
        cat, status = fm.get("status_category"), fm.get("status", "?")
        mine = branches.get(key, [])
        unmerged = [b for b in mine if b["state"] == "open" and b["ahead"] > 0]
        recent = [b for b in mine if t - b["last"] <= stale]
        if cat == "done" and unmerged:
            findings.append((key, f"{status} in Jira, but unmerged commits on {where(unmerged)}"))
        elif cat == "todo" and recent:
            findings.append((key, f"{status} in Jira, but recent commits on {where(recent)}"))
        elif cat != "done" and mine and all(b["state"] in ("merged", "gone") for b in mine):
            findings.append((key, f"every branch is merged or deleted upstream ({where(mine)}), "
                                  f"but Jira still says {status}"))
        elif cat == "in-progress":
            seen = [b["last"] for b in mine] + [x for x in [parse_ts(fm.get("updated"))] if x]
            if seen and t - max(seen) > stale:
                findings.append((key, f"{status}, but no commit or Jira update for "
                                      f"{(t - max(seen)).days} days"))
    projects = {k.split("-")[0] for k in tickets}
    for key, infos in sorted(branches.items()):
        fresh = [b for b in infos if t - b["last"] <= 2 * stale]
        if key not in tickets and key.split("-")[0] in projects and fresh:
            findings.append((key, f"no mirrored ticket for {where(fresh)}"))

    lines = ["---", "type: index", "title: Drift report", "---", "# Drift report", "",
             "Generated by `brain drift` from the Jira mirror and local git branches; do not edit.",
             f"A ticket is stale after {stale_days} days. Branch state comes from local refs only.",
             ""]
    lines += [f"- [[{key}]] {text}" for key, text in findings] or ["Nothing out of step."]
    write_if_changed(os.path.join(vault, "indexes", "drift.md"), "\n".join(lines) + "\n")
    print(f"drift: {len(findings)} finding(s) across {len(tickets)} ticket(s)")
    return findings


# -------------------------------------------------------------------- index

SCHEMA = """
CREATE TABLE IF NOT EXISTS notes(
  path TEXT PRIMARY KEY, stem TEXT, title TEXT, type TEXT, status TEXT,
  updated TEXT, mtime REAL, size INTEGER);
CREATE TABLE IF NOT EXISTS links(src TEXT, dst TEXT);
CREATE INDEX IF NOT EXISTS links_dst ON links(dst);
CREATE INDEX IF NOT EXISTS links_src ON links(src);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  path UNINDEXED, title, body, tokenize='porter unicode61');
"""
LINK_RE = re.compile(r"\[\[([^\]|#]+)")


def open_index(vault):
    os.makedirs(os.path.join(vault, ".brain"), exist_ok=True)
    db = sqlite3.connect(os.path.join(vault, ".brain", "index.sqlite"))
    db.executescript(SCHEMA)
    return db


def note_files(vault):
    for root, dirs, files in os.walk(vault):
        rel = os.path.relpath(root, vault)
        if rel == ".":
            dirs[:] = [d for d in dirs if d not in NO_INDEX]
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            # Files at the top (guide, schema, configuration) are not notes.
            if name.endswith(".md") and rel != ".":
                yield os.path.normpath(os.path.join(rel, name))


def clean_body(body):
    body = re.sub(r"<!--.*?-->\n?", "", body, flags=re.S)
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def cmd_index(vault, quiet=False):
    db = open_index(vault)
    known = {p: (m, s) for p, m, s in db.execute("SELECT path, mtime, size FROM notes")}
    seen, changed = set(), 0
    for rel in note_files(vault):
        seen.add(rel)
        st = os.stat(os.path.join(vault, rel))
        if known.get(rel) == (st.st_mtime, st.st_size):
            continue
        fm_lines, body = split_note(read(os.path.join(vault, rel)))
        fm = fm_dict(fm_lines)
        stem = os.path.splitext(os.path.basename(rel))[0]
        heading = re.search(r"^# (.+)$", body, re.M)
        title = fm.get("title") or (heading.group(1) if heading else stem)
        for table in ("notes", "links", "fts"):
            db.execute(f"DELETE FROM {table} WHERE {'src' if table == 'links' else 'path'} = ?", (rel,))
        db.execute("INSERT INTO notes VALUES (?,?,?,?,?,?,?,?)",
                   (rel, stem, str(title), str(fm.get("type", "")), str(fm.get("status", "")),
                    str(fm.get("updated", "")), st.st_mtime, st.st_size))
        targets = set(LINK_RE.findall(body))
        for field in ("tickets", "efforts", "systems", "people", "parent"):
            value = fm.get(field)
            targets.update(value if isinstance(value, list) else [value] if value else [])
        db.executemany("INSERT INTO links VALUES (?,?)",
                       [(rel, os.path.basename(str(x).strip())) for x in targets if str(x).strip()])
        db.execute("INSERT INTO fts VALUES (?,?,?)", (rel, str(title), clean_body(body)))
        changed += 1
    gone = set(known) - seen
    for rel in gone:
        for table in ("notes", "links", "fts"):
            db.execute(f"DELETE FROM {table} WHERE {'src' if table == 'links' else 'path'} = ?", (rel,))
    db.commit()
    if not quiet:
        print(f"index: {len(seen)} note(s), {changed} updated, {len(gone)} removed")
    return db


# ------------------------------------------------------------------ context

def _terms(query):
    words = re.findall(r"[A-Za-z0-9_]{3,}", query)
    return [w for w in words if w.lower() not in STOPWORDS]


def _excerpt(text, terms, size):
    if len(text) <= size:
        return text
    low = text.lower()
    hits = [low.find(t.lower()) for t in terms]
    hits = [h for h in hits if h >= 0]
    start = max(0, min(hits) - size // 4) if hits else 0
    if start:
        start = text.rfind("\n", 0, start) + 1 or start
    piece = text[start:start + size].rstrip()
    return ("[...] " if start else "") + piece + " [...]"


def cmd_context(vault, query, max_chars=12000, limit=8):
    db = cmd_index(vault, quiet=True)
    # A ticket key is looked up by name; as search words ("ABC", "123") it
    # would match every ticket in the project.
    terms = _terms(re.sub(KEY_RE.pattern, " ", query, flags=re.I))
    order = {}  # path -> why, in rank order

    def add(path, why):
        order.setdefault(path, why)

    keys = set(KEY_RE.findall(query.upper())) | {query.strip()}
    seeds = [r[0] for k in sorted(keys)
             for r in db.execute("SELECT path FROM notes WHERE stem = ? OR path = ?", (k, k))]
    for path in seeds:
        add(path, "asked for")
    for path in seeds:
        stem = os.path.splitext(os.path.basename(path))[0]
        for (dst,) in db.execute(
                "SELECT n.path FROM links l JOIN notes n ON n.stem = l.dst WHERE l.src = ?", (path,)):
            add(dst, f"linked from {stem}")
        for (src,) in db.execute("SELECT src FROM links WHERE dst = ?", (stem,)):
            add(src, f"links to {stem}")
    if terms:
        match = " OR ".join(f'"{t}"' for t in terms)
        for (path,) in db.execute(
                "SELECT path FROM fts WHERE fts MATCH ? ORDER BY bm25(fts, 0, 4.0, 1.0) LIMIT ?",
                (match, limit)):
            add(path, "text match")

    out, left_out, remaining = [], [], max_chars
    for path, why in order.items():
        cap = min(max_chars // 2 if why == "asked for" else max_chars // 8, remaining - 120)
        if cap < 200:
            left_out.append(path)
            continue
        title, kind, status, updated = db.execute(
            "SELECT title, type, status, updated FROM notes WHERE path = ?", (path,)).fetchone()
        meta = ", ".join(x for x in (kind, status, updated[:10], why) if x)
        body = clean_body(split_note(read(os.path.join(vault, path)))[1])
        if kind in ("effort", "system"):
            # A hub opens with its current state; lead with that, whatever the order in the file.
            sec = _sections(body)
            first = [k for k in ("summary", "waiting on", "next", "help wanted") if "".join(sec.get(k, [])).strip()]
            if first:
                lead = "\n".join(f"## {k.capitalize()}\n" + "\n".join(sec[k]).strip() for k in first)
                rest = "\n".join(f"## {k}\n" + "\n".join(v) for k, v in sec.items() if k not in first)
                body = clean_body(lead + "\n\n" + rest)
        chunk = f"## {path}\n({meta})\n\n{_excerpt(body, terms, cap)}\n"
        out.append(chunk)
        remaining -= len(chunk)
    head = f"# Context for: {query}\n"
    if not out:
        print(head + "\nNothing in the notebook matches.")
        return ""
    text = head + "\n" + "\n".join(out)
    if left_out:
        text += "\nNot included (open if needed): " + ", ".join(left_out[:20]) + "\n"
    print(text, end="")
    return text


# -------------------------------------------------------------------- daily
#
# One note per day from what the machine already recorded: the Claude Code
# event log and WakaTime files that services.daily-timeline collects, and the
# git reflogs under the git roots. Times and names only (repo, branch, ticket
# key, file name, window title, the logged opening of each prompt); no file
# contents. All times are local.

DAILY_START = "<!-- brain:daily:start -->"
DAILY_END = "<!-- brain:daily:end -->"
REFLOG_RE = re.compile(r"^[0-9a-f]+ [0-9a-f]+ .*? (\d+) [+-]\d{4}\t(.*)$")
CHECKOUT_RE = re.compile(r"^checkout: moving from (\S+) to (\S+)")
REBASE_RE = re.compile(r"^(pull --rebase|rebase)( -[a-z])* ?\((\w+)\)")
QUIET_MINUTES = 20
IDLE_SECONDS = 300


def _hm(t):
    return t.astimezone().strftime("%H:%M")


def _span(a, b):
    return _hm(a) if _hm(a) == _hm(b) else f"{_hm(a)}-{_hm(b)}"


def _day_bounds(day):
    start = dt.datetime.strptime(day, "%Y-%m-%d")
    return start.astimezone(), (start + dt.timedelta(days=1)).astimezone()


def _short_path(path):
    home = os.path.expanduser("~")
    return path[len(home) + 1:] if path.startswith(home + os.sep) else path


def _json_file(path, default):
    try:
        return json.loads(read(path))
    except (OSError, ValueError):
        return default


def read_claude_log(tdir, day):
    """-> sessions in order of first event: {id, repo, branch, events[(time, event, prompt)]}."""
    sessions = {}
    try:
        lines = read(os.path.join(tdir, "claude", day + ".jsonl")).splitlines()
    except OSError:
        return None
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        t = parse_ts(e.get("ts")) if isinstance(e, dict) else None
        if not t or not e.get("session"):
            continue
        s = sessions.setdefault(e["session"], {"id": e["session"], "events": []})
        s["repo"] = _short_path(str(e.get("repo") or "?"))
        s["branch"] = e.get("branch") or s.get("branch")
        s["events"].append((t, e.get("event"), e.get("prompt")))
    for s in sessions.values():
        s["events"].sort(key=lambda x: x[0])
        live = [x for x in s["events"] if x[1] != "SessionEnd"]  # SessionEnd is unreliable
        s["waiting"] = bool(live) and live[-1][1] == "Stop"
        s["prompts"], s["worked"] = [], dt.timedelta()
        for i, (t, event, prompt) in enumerate(s["events"]):
            if event != "UserPromptSubmit":
                continue
            nxt = next((x for x in s["events"][i + 1:] if x[1] in ("Stop", "UserPromptSubmit")), None)
            stop = nxt[0] if nxt and nxt[1] == "Stop" else None
            if stop:
                s["worked"] += stop - t
            # A background task reporting back arrives as a prompt; it is not one.
            if (prompt or "").lstrip().startswith("<task-notification>"):
                s["notices"] = s.get("notices", 0) + 1
            else:
                s["prompts"].append((t, prompt or ""))
    return sorted(sessions.values(), key=lambda s: s["events"][0][0])


def wakatime_totals(tdir, day, spans):
    """Minutes by activity. From the raw heartbeats with a 5-minute idle
    cut-off when they are still on disk, else from the spans as collected."""
    beats = _json_file(os.path.join(tdir, "wakatime", day + ".heartbeats.json"), {})
    data = beats.get("data") if isinstance(beats, dict) else None
    times = {}
    for h in data or []:
        if isinstance(h, dict) and isinstance(h.get("time"), (int, float)):
            times.setdefault(str(h.get("category") or "unknown"), []).append(h["time"])
    if times:
        out = {}
        for activity, ts in times.items():
            ts.sort()
            out[activity] = round(sum(b - a for a, b in zip(ts, ts[1:]) if b - a <= IDLE_SECONDS) / 60)
        return out, "5-minute idle cut-off"
    out = {}
    for sp in spans:
        out[sp["activity"]] = out.get(sp["activity"], 0) + int(sp.get("minutes") or 0)
    return out, "from the collected spans; the raw heartbeats are no longer kept"


def reflog_files(roots):
    """-> [(label, gitdir)] for every logs/HEAD: each repository's own, its
    submodules' and all of their worktrees'."""
    return [(label, gitdir) for label, gitdir in git_dirs(roots, worktrees=True)
            if os.path.isfile(os.path.join(gitdir, "logs", "HEAD"))]


def read_reflogs(roots, start, end):
    """-> (events, left): events are (time, label, branches, text, end time);
    left lists branches worked on in the day, then switched away from for good.
    A checkout belongs to both the branch left and the branch entered."""
    events, left_notes = [], []
    for label, gitdir in reflog_files(roots):
        try:
            head = read(os.path.join(gitdir, "HEAD")).strip()
            lines = read(os.path.join(gitdir, "logs", "HEAD")).splitlines()
        except OSError:
            continue
        branch = head[16:] if head.startswith("ref: refs/heads/") else None
        day_lines = []
        for line in lines:
            m = REFLOG_RE.match(line)
            if not m:
                continue
            t = dt.datetime.fromtimestamp(int(m.group(1)), dt.timezone.utc)
            day_lines.append((t, m.group(2)))
        # The branch before the first checkout in the log is not recorded; the
        # checkouts themselves give it from then on.
        first = next((CHECKOUT_RE.match(msg) for _, msg in day_lines if CHECKOUT_RE.match(msg)), None)
        current = first.group(1) if first else branch
        left, worked = {}, set()
        rebase = None
        for t, msg in day_lines:
            co = CHECKOUT_RE.match(msg)
            inside = start <= t < end
            if co:
                if inside:
                    events.append((t, label, (co.group(1), co.group(2)),
                                   f"checkout from {co.group(1)} to {co.group(2)}", t))
                    left[co.group(1)] = t
                    left.pop(co.group(2), None)
                current = co.group(2)
                continue
            if not inside:
                continue
            rb = REBASE_RE.match(msg)
            if rb:
                # One line per rebase: start to finish, the picks left out.
                if rb.group(3) == "start" or rebase is None:
                    rebase = [t, t, current]
                    events.append(rebase)
                rebase[1] = t
                worked.add(current)
                continue
            rebase = None
            if msg.startswith("commit"):
                kind, _, subject = msg.partition(": ")
                text = ("amend: " if "amend" in kind else "commit: ") + subject[:100]
            elif msg.startswith("reset: moving to "):
                text = "reset to " + msg[17:][:60]
            else:
                text = msg[:100]
            worked.add(current)
            events.append((t, label, (current,), text, t))
        events[:] = [
            (e[0], label, (e[2],), f"rebase ({_span(e[0], e[1])})", e[1]) if isinstance(e, list) else e
            for e in events
        ]
        for name, t in sorted(left.items(), key=lambda kv: kv[1]):
            if name in worked and name != current:
                left_notes.append(f"`{name}` in {label}: left at {_hm(t)} and not returned to")
    return sorted(events, key=lambda e: e[0]), left_notes


def jj_repos_touched(roots, start, end):
    out = []
    for repo in find_repos(roots):
        heads = os.path.join(repo, ".jj", "repo", "op_heads", "heads")
        try:
            t = dt.datetime.fromtimestamp(os.path.getmtime(heads), dt.timezone.utc)
        except OSError:
            continue
        if start <= t < end:
            out.append(os.path.basename(repo))
    return out


def build_daily(day, tdir, roots):
    """-> (markdown block, covers-until time) or (None, None) for a day with no signal."""
    start, end = _day_bounds(day)
    sessions = read_claude_log(tdir, day) if tdir else None
    spans_raw = _json_file(os.path.join(tdir, "wakatime", day + ".spans.json"), None) if tdir else None
    spans = []
    for sp in spans_raw if isinstance(spans_raw, list) else []:
        a, b = parse_ts(sp.get("start")), parse_ts(sp.get("end"))
        if a and b:
            spans.append({**sp, "a": a, "b": b})
    git, left_notes = read_reflogs(roots, start, end)

    # Presence: what the owner did (windows in front, prompts, git), not what
    # Claude did; "covers until" is the last signal of any kind.
    intervals = [(sp["a"], sp["b"]) for sp in spans] + [(e[0], e[4]) for e in git]
    everything = [x for pair in intervals for x in pair]
    for s in sessions or []:
        everything += [e[0] for e in s["events"]]
        intervals += [(e[0], e[0]) for e in s["events"] if e[1] in ("UserPromptSubmit", "SessionStart")]
    if not everything:
        return None, None
    covers = max(everything)

    out = [f"# Daily timeline snapshot - {day}",
           f"Covers until: {_hm(covers)} {covers.astimezone().strftime('%Z')}", "", "## Presence"]
    if intervals:
        intervals.sort()
        out.append(f"First signal {_hm(intervals[0][0])}, last {_hm(max(b for _, b in intervals))}.")
        quiet, reach = [], intervals[0][1]
        for a, b in intervals[1:]:
            if (a - reach).total_seconds() >= QUIET_MINUTES * 60:
                quiet.append(f"- quiet {_hm(reach)}-{_hm(a)} ({int((a - reach).total_seconds() // 60)} min)")
            reach = max(reach, b)
        out += quiet or [f"No quiet stretch of {QUIET_MINUTES} minutes or more."]
    else:
        out.append("No signal from the owner (only Claude finishing work).")

    out += ["", "## Git by ticket"]
    groups = {}
    for t, label, branches, text, _end in git:
        for branch in branches:
            keys = KEY_RE.findall(f"{branch or ''} {label}".upper())
            rows = groups.setdefault(keys[0] if keys else (branch or "(detached)"), [])
            if (t, label, text) not in rows:
                rows.append((t, label, text))
    for key, rows in sorted(groups.items(), key=lambda kv: kv[1][0][0]):
        labels = sorted({r[1] for r in rows})
        out.append(f"### {key}: {', '.join(labels)}, {_span(rows[0][0], rows[-1][0])}")
        out += [f"- {_hm(t)} {text}" + (f" [{label}]" if len(labels) > 1 else "") for t, label, text in rows]
    if not groups:
        out.append("No reflog entries.")
    out += [f"- Left mid-work: {n}" for n in left_notes]

    out += ["", "## WakaTime"]
    if spans:
        totals, how = wakatime_totals(tdir, day, spans)
        out.append(f"Minutes by activity ({how}): "
                   + ", ".join(f"{k} {v}" for k, v in sorted(totals.items(), key=lambda kv: -kv[1])))
        out.append("")
        for sp in sorted(spans, key=lambda x: x["a"]):
            if int(sp.get("minutes") or 0) < 2:
                continue
            what = "; ".join(str(w) for w in (sp.get("what") or [])[:5])
            branch = f" [{sp['branch']}]" if sp.get("branch") else ""
            out.append(f"- {_hm(sp['a'])}-{_hm(sp['b'])} {sp['activity']}{branch}" + (f": {what}" if what else ""))
    else:
        out.append("No WakaTime spans.")

    out += ["", "## Claude Code sessions"]
    waiting = []
    for s in sessions or []:
        mark = " - waiting on me" if s["waiting"] else ""
        where = f"{s['repo']} [{s.get('branch') or '?'}]"
        out.append(f"### {where}, {_span(s['events'][0][0], s['events'][-1][0])}{mark}")
        notices = f", {s['notices']} background-task notice(s)" if s.get("notices") else ""
        out.append(f"{len(s['prompts'])} prompt(s){notices}; Claude worked "
                   f"{int(s['worked'].total_seconds() // 60)} min. Session {s['id'][:8]}.")
        out += [f"- {_hm(t)} {prompt}" for t, prompt in s["prompts"]]
        if s["waiting"]:
            waiting.append(f"Claude session waiting on me: {where}, since {_hm(s['events'][-1][0])}"
                           if s["events"][-1][1] == "Stop" else f"Claude session waiting on me: {where}")
    if not sessions:
        out.append("No Claude Code events.")

    out += ["", "## Open threads"]
    out += [f"- {w}" for w in waiting] + [f"- Branch left mid-work: {n}" for n in left_notes]
    if not waiting and not left_notes:
        out.append("None.")

    out += ["", "## Not available"]
    missing = []
    if sessions is None:
        missing.append("Claude Code log: no file for the day")
    if spans_raw is None:
        missing.append("WakaTime: no spans file for the day")
    elif not spans:
        missing.append("WakaTime: no activity recorded")
    if not git:
        missing.append("Git: no reflog entries in the day")
    jj = jj_repos_touched(roots, start, end)
    if jj:
        missing.append("jj repos touched (no reflog to read): " + ", ".join(jj))
    out += [f"- {m}" for m in missing] or ["Nothing missing."]
    return "\n".join(out), covers


def cmd_daily(vault, tdir, roots, days=(), recent=4):
    if not days:
        today = now().date()
        days = [(today - dt.timedelta(days=i)).isoformat() for i in range(recent)]
    written = []
    for day in sorted(days):
        block, covers = build_daily(day, tdir, roots)
        if block is None:
            continue
        path = os.path.join(vault, "daily", day + ".md")
        fm_lines, body = split_note(read(path)) if os.path.exists(path) else ([], "")
        owned = {"type": "daily", "title": f"Daily timeline {day}", "date": day,
                 "covers_until": covers.astimezone().strftime("%Y-%m-%dT%H:%M")}
        block = f"{DAILY_START}\n{block}\n{DAILY_END}"
        s, e = body.find(DAILY_START), body.find(DAILY_END)
        if s != -1 and e > s:
            body = body[:s] + block + body[e + len(DAILY_END):]
        else:
            body = block + ("\n\n" + body.lstrip("\n") if body.strip() else "\n\n## Notes\n\n")
        if write_if_changed(path, render(merge_frontmatter(fm_lines, owned, set(owned)), body)):
            written.append(day)
    print(f"daily: {len(written)} note(s) written" + (f" ({', '.join(written)})" if written else ""))
    return written


# -------------------------------------------------------------------- usage

KINDS = ("input", "cache_write", "cache_read", "output")
USAGE_FIELDS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
                "output_tokens")


def _counts(usage):
    return [int(usage.get(f) or 0) for f in USAGE_FIELDS]


def _local_day(value):
    ts = parse_ts(value)
    return ts.astimezone().strftime("%Y-%m-%d") if ts else None


def scan_transcripts(claude_dir):
    """Claude Code session transcripts -> {(day, source, model): [4 counts, messages]}.

    Each line of <claude_dir>/**/*.jsonl is one event; an assistant event
    carries the API's usage for that reply. A reply is written once per
    content block and again when a session is resumed into a new file, always
    with the same message id, so each id is counted once (its last line wins).
    """
    seen = {}
    home = os.path.expanduser("~")
    for root, _dirs, files in os.walk(claude_dir):
        for name in files:
            if not name.endswith(".jsonl"):
                continue
            try:
                with open(os.path.join(root, name), encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if '"usage"' not in line:
                            continue
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue
                        msg = event.get("message") if isinstance(event, dict) else None
                        if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
                            continue
                        model = str(msg.get("model") or "unknown")
                        day = _local_day(event.get("timestamp"))
                        if not day or model.startswith("<"):
                            continue
                        cwd = str(event.get("cwd") or "unknown")
                        if cwd.startswith(home + os.sep):
                            cwd = cwd[len(home) + 1:]
                        key = msg.get("id") or f"{root}/{name}:{event.get('uuid')}"
                        seen[key] = ((day, "claude-code: " + cwd, model), _counts(msg["usage"]))
            except OSError:
                continue
    totals = {}
    for key, counts in seen.values():
        row = totals.setdefault(key, [0, 0, 0, 0, 0])
        for i, n in enumerate(counts):
            row[i] += n
        row[4] += 1
    return totals


def scan_usage_log(label, path):
    """A job's own log: one JSON object per model call, as `claude -p
    --output-format json` reports it ({ts, call, usage, modelUsage})."""
    totals = {}
    try:
        lines = read(path).splitlines()
    except OSError:
        return totals
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or not isinstance(event.get("usage"), dict):
            continue
        day = _local_day(event.get("ts"))
        if not day:
            continue
        models = event.get("modelUsage")
        model = sorted(models)[0] if isinstance(models, dict) and models else "unknown"
        source = f"{label}: {event.get('call') or 'call'}"
        row = totals.setdefault((day, source, model), [0, 0, 0, 0, 0])
        for i, n in enumerate(_counts(event["usage"])):
            row[i] += n
        row[4] += 1
    return totals


def _fmt(n):
    return f"{n:,}"


def _table(title, first, rows):
    """rows: [(label, [4 counts, messages])], already ordered."""
    lines = ["", f"## {title}", "",
             f"| {first} | Input | Cache write | Cache read | Output | Calls |",
             "|---|---:|---:|---:|---:|---:|"]
    lines += [f"| {label} | " + " | ".join(_fmt(n) for n in row) + " |" for label, row in rows]
    return lines if rows else []


def cmd_usage(vault, claude_dir, logs, days=45):
    found = scan_transcripts(claude_dir) if claude_dir and os.path.isdir(claude_dir) else {}
    for label, path in logs.items():
        found.update(scan_usage_log(label, path))

    # Transcripts are cleaned up after a few weeks, so totals are kept in a
    # ledger. A day's total only shrinks when its transcripts have been
    # removed: keep whichever reading counted more calls.
    ledger_path = os.path.join(vault, ".brain", "usage.json")
    ledger = {}
    if os.path.exists(ledger_path):
        try:
            ledger = {tuple(k.split("\t")): v for k, v in json.loads(read(ledger_path)).items()}
        except ValueError:
            ledger = {}
    for key, row in found.items():
        if key not in ledger or row[4] >= ledger[key][4]:
            ledger[key] = row
    os.makedirs(os.path.dirname(ledger_path), exist_ok=True)
    write_if_changed(ledger_path, json.dumps(
        {"\t".join(k): v for k, v in sorted(ledger.items())}, indent=0) + "\n")

    def group(index, since=None):
        out = {}
        for key, row in ledger.items():
            if since and key[0] < since:
                continue
            total = out.setdefault(key[index], [0, 0, 0, 0, 0])
            for i, n in enumerate(row):
                total[i] += n
        return out

    today = now()
    since = (today - dt.timedelta(days=days - 1)).strftime("%Y-%m-%d")
    week = (today - dt.timedelta(days=6)).strftime("%Y-%m-%d")
    by_size = lambda item: -sum(item[1][:4])  # noqa: E731
    lines = ["---", "type: index", "title: Token usage", "---", "# Token usage", "",
             "Generated by `brain usage` from Claude Code's session transcripts and the usage",
             "logs of scheduled jobs on this machine; do not edit. It does not include work",
             "done in the Claude apps (chats and their scheduled tasks), which is recorded",
             "only on the provider's side. The four kinds of token are priced very",
             "differently (cache reads are the cheapest by far), so compare like with like."]
    lines += _table(f"By day (last {days} days)", "Day",
                    sorted(group(0, since).items(), reverse=True))
    lines += _table("By source, last 7 days", "Source", sorted(group(1, week).items(), key=by_size))
    lines += _table(f"By source, last {days} days", "Source",
                    sorted(group(1, since).items(), key=by_size))
    lines += _table(f"By model, last {days} days", "Model",
                    sorted(group(2, since).items(), key=by_size))
    if not ledger:
        lines += ["", "No usage found yet."]
    write_if_changed(os.path.join(vault, "indexes", "token-usage.md"), "\n".join(lines) + "\n")
    days_seen = sorted({k[0] for k in ledger})
    span = f"{days_seen[0]} to {days_seen[-1]}" if days_seen else "no days"
    print(f"usage: {sum(r[4] for r in found.values()):,} call(s) read now; "
          f"ledger covers {span} ({len(days_seen)} day(s))")
    return ledger


# ---------------------------------------------------------------------- mrs
#
# GitLab is the source of truth for merge requests. This reads the ones the
# owner wrote or reviews, mirrors each into mrs/<name>.md, and works out from
# the facts what each needs next and from whom (the rules are in the vault's
# SCHEMA.md and in mr_next below). It only ever reads from GitLab.

CONFIG_NAME = "brain-config.md"
CONFIG_TEMPLATE = """\
---
type: config
title: brain configuration
# How long a merged merge request stays on the board.
merged_keep_days: 14
---
# brain configuration

Settings for the scripts. How each group of repositories ships (QA branch,
migration rules, what a merge deploys to) is a note of its own under `flows/`;
start one with `brain new flow <name>`. See `SCHEMA.md`.
"""
NO_FLOW = {"name": "", "projects": [], "qa_branch": "", "migration_paths": [],
           "migration_blocked_hours": "", "merge_deploys_to": "", "prod_job": ""}
MR_START = "<!-- brain:mr:start -->"
MR_END = "<!-- brain:mr:end -->"
MR_KEYS = ["type", "title", "mr", "project", "project_id", "iid", "url", "role", "state", "draft",
           "author", "source_branch", "target_branch", "tickets", "sha", "updated", "who", "next"]
QA_LINE = re.compile(r"^- qa:\s*(passed|failed)\s*\|\s*([^|]*)\|\s*([0-9a-f]{6,40})\b", re.M | re.I)
ORDER_LINE = re.compile(r"^- order:\s*(\d+)", re.M | re.I)
FOLLOW_LINE = re.compile(r"^- follow-up:\s*(\S.*)$", re.M | re.I)


def load_config(vault):
    cfg = {"merged_keep_days": "14"}
    path = os.path.join(vault, CONFIG_NAME)
    if os.path.exists(path):
        cfg.update({k: v for k, v in fm_dict(split_note(read(path))[0]).items() if k in cfg})
    return cfg


def load_flows(vault):
    """flows/*.md: how each group of repositories ships. `projects` holds
    regular expressions matched against a project's full path."""
    flows = []
    folder = os.path.join(vault, "flows")
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if not name.endswith(".md"):
            continue
        fm = fm_dict(split_note(read(os.path.join(folder, name)))[0])
        flow = {**NO_FLOW, **{k: v for k, v in fm.items() if k in NO_FLOW}, "name": name[:-3]}
        for key in ("projects", "migration_paths"):
            if not isinstance(flow[key], list):
                flow[key] = [flow[key]] if flow[key] else []
        flows.append(flow)
    return flows


def flow_for(flows, project):
    for flow in flows:
        if any(re.search(rx, project) for rx in flow["projects"]):
            return flow
    return NO_FLOW


class GitLab:
    """Read-only GitLab REST client. The token is read from a file at run
    time and is never printed."""

    def __init__(self, host, token):
        host = host.strip().rstrip("/")
        if not host.startswith("http"):
            host = "https://" + host
        self.base = host if "/api/" in host else host + "/api/v4"
        self.token = token.strip()
        self.bearer = False

    def _open(self, url):
        header = ("Authorization", "Bearer " + self.token) if self.bearer else ("PRIVATE-TOKEN", self.token)
        req = urllib.request.Request(url, headers={header[0]: header[1], "Accept": "application/json"})
        return urllib.request.urlopen(req, timeout=30)

    def page(self, path, params):
        url = self.base + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
        try:
            resp = self._open(url)
        except urllib.error.HTTPError as err:
            # A personal token goes in PRIVATE-TOKEN, an OAuth token in Authorization.
            if err.code != 401 or self.bearer:
                raise
            self.bearer = True
            resp = self._open(url)
        with resp:
            return json.load(resp), resp.headers.get("x-next-page") or ""

    def get(self, path, **params):
        return self.page(path, params)[0]

    def get_all(self, path, pages=5, **params):
        out, page = [], "1"
        while page and pages > 0:
            data, page = self.page(path, {**params, "page": page})
            out += data
            pages -= 1
        return out


def _who(user):
    return (user or {}).get("username") or (user or {}).get("name") or "?"


def mr_name(mr):
    ref = (mr.get("references") or {}).get("full") or ""
    project = ref.split("!")[0].split("/")[-1] or str(mr.get("project_id"))
    return "mr-" + re.sub(r"[^a-z0-9]+", "-", project.lower()).strip("-") + f"-{mr['iid']}"


def mr_facts(api, mr, role, me, flows, cache, note_body):
    """Everything mr_next needs, from GitLab and from the owner's lines in the note."""
    pid, iid = mr["project_id"], mr["iid"]
    base = f"/projects/{pid}/merge_requests/{iid}"
    detail = api.get(base)
    approvals = api.get(base + "/approvals")
    versions = api.get(base + "/versions", per_page=20)
    notes = api.get(base + "/notes", sort="desc", order_by="created_at", per_page=100)
    sha = detail.get("sha") or mr.get("sha") or ""
    project = ((detail.get("references") or {}).get("full") or "").split("!")[0]
    pushes = [parse_ts(v.get("created_at")) for v in versions if isinstance(v, dict)]
    mine = [parse_ts(n.get("created_at")) for n in notes
            if isinstance(n, dict) and _who(n.get("author")) == me["username"]]
    approvers = [_who(a.get("user")) for a in approvals.get("approved_by") or []]

    flow = flow_for(flows, project)
    needs_qa = bool(flow["qa_branch"])
    on_qa = None
    if needs_qa and sha and role == "author":
        refs = api.get_all(f"/projects/{pid}/repository/commits/{sha}/refs", type="branch", per_page=100)
        on_qa = any(r.get("name") == flow["qa_branch"] for r in refs)

    # Which paths an MR changes only moves when it is pushed to: cache by commit.
    migration = False
    if flow["migration_paths"] and role == "author" and sha:
        cached = cache.get(f"{pid}!{iid}")
        if not cached or cached.get("sha") != sha:
            diffs = api.get_all(base + "/diffs", per_page=100)
            paths = [d.get(k) for d in diffs for k in ("new_path", "old_path") if d.get(k)]
            cached = {"sha": sha, "migration": any(
                re.search(rx, p) for rx in flow["migration_paths"] for p in paths)}
            cache[f"{pid}!{iid}"] = cached
        migration = cached["migration"]

    qa = None
    for m in QA_LINE.finditer(note_body or ""):
        if sha.startswith(m.group(3).lower()):
            qa = m.group(1).lower()
    order = ORDER_LINE.search(note_body or "")
    follow = FOLLOW_LINE.search(note_body or "")
    title = detail.get("title") or ""
    status = detail.get("detailed_merge_status") or detail.get("merge_status") or ""
    return {
        "role": role, "state": detail.get("state") or mr.get("state"),
        "draft": bool(detail.get("draft") or detail.get("work_in_progress")),
        "title": detail.get("title") or "", "url": detail.get("web_url") or "",
        "project": project, "project_id": pid, "iid": iid, "sha": sha,
        "author": _who(detail.get("author")),
        "source_branch": detail.get("source_branch") or "", "target_branch": detail.get("target_branch") or "",
        "reviewers": [_who(r) for r in detail.get("reviewers") or []],
        "labels": [str(x) for x in detail.get("labels") or []],
        "updated": detail.get("updated_at"), "created": parse_ts(detail.get("created_at")),
        "merged_at": parse_ts(detail.get("merged_at")),
        "needs_rebase": bool(detail.get("has_conflicts")) or status in ("need_rebase", "conflict"),
        "pipeline": (detail.get("head_pipeline") or {}).get("status") or "",
        "threads_open": detail.get("blocking_discussions_resolved") is False,
        "approvals_left": int(approvals.get("approvals_left") or 0),
        "approvals_required": int(approvals.get("approvals_required") or 0),
        "approvers": approvers, "approved_by_me": me["username"] in approvers,
        "last_push": max([p for p in pushes if p], default=None),
        "my_last": max([m for m in mine if m], default=None),
        "needs_qa": needs_qa, "on_qa": on_qa, "qa": qa, "migration": migration,
        "order": int(order.group(1)) if order else None, "blocked_by": None, "flow": flow,
        # A revert undoes work that usually still has to land some other way.
        "revert": bool(re.match(r"revert\b", detail.get("source_branch") or "", re.I)
                       or re.match(r"revert\b", title, re.I)),
        "follow_up": follow.group(1).strip() if follow else None,
    }


def _in_blocked_hours(flow, when):
    m = re.match(r"(\d\d):(\d\d)-(\d\d):(\d\d)", str(flow.get("migration_blocked_hours") or ""))
    if not m or when.weekday() >= 5:
        return False
    a, b, c, d = (int(x) for x in m.groups())
    return (a, b) <= (when.hour, when.minute) < (c, d)


def mr_next(f, when):
    """-> (who, what): who is "me", "them" or "-" (nothing to do). First match wins."""
    flow = f["flow"]
    if f["state"] == "merged":
        day = f" {f['merged_at'].astimezone().strftime('%Y-%m-%d')}" if f["merged_at"] else ""
        if f["revert"] and f["role"] == "author" and not f["follow_up"]:
            return "me", f"merged{day}: decide what follows this revert (add `- follow-up:` to its note)"
        # What a merge sets off depends on how the project ships.
        if flow["merge_deploys_to"] == "production":
            return "-", f"merged{day}; deploys to production by itself"
        if flow["name"]:
            return "-", f"merged{day}; the production deploy is a separate step, not tracked yet"
        return "-", f"merged{day}"
    if f["state"] != "opened":
        return "-", f["state"] or "closed"
    if f["role"] == "author":
        if f["draft"]:
            return "me", "finish the draft"
        if f["blocked_by"]:
            return "-", f"blocked by {f['blocked_by']}"
        if f["needs_rebase"]:
            return "me", "rebase (approvals will reset)"
        if f["pipeline"] == "failed":
            return "me", "fix the pipeline"
        if f["threads_open"]:
            return "me", "answer review threads"
        if f["approvals_left"] > 0:
            if not f["reviewers"] and not f["approvers"]:
                return "me", "request a review"
            return "them", f"review ({f['approvals_left']} approval(s) short)"
        if f["needs_qa"] and f["on_qa"] is False:
            return "me", "deploy to QA"
        if f["needs_qa"] and f["qa"] == "failed":
            return "me", "fix what QA found"
        if f["needs_qa"] and f["qa"] != "passed":
            return "me", "test in QA"
        if f["pipeline"] in ("running", "pending", "created"):
            return "-", "pipeline running"
        if f["migration"] and flow["migration_blocked_hours"]:
            return "me", "merge after hours (migration)" if _in_blocked_hours(flow, when) \
                else "merge now (migration; the after-hours window is open)"
        if flow["merge_deploys_to"] == "production":
            return "me", "merge (deploys to production)"
        return "me", "merge"
    if f["draft"]:
        return "them", "still a draft"
    if not f["my_last"] and not f["approved_by_me"]:
        return "me", "review"
    if f["last_push"] and (not f["my_last"] or f["last_push"] > f["my_last"]):
        return "me", "review again (pushed since my last look)"
    if not f["approved_by_me"] and f["approvals_left"] > 0 and not f["threads_open"]:
        return "me", "finish the review (not yet approved)"
    return "them", "waiting on the author"


def mr_block(f, who, what):
    def yes(v):
        return "-" if v is None else ("yes" if v else "no")

    def day(t):
        return t.astimezone().strftime("%Y-%m-%d %H:%M") if t else "-"

    rows = [
        ("Flow", f["flow"]["name"] or "- (no note under flows/ matches this project)"),
        ("Next", f"**{what}**" + ({"me": " (my move)", "them": " (waiting on others)"}.get(who, ""))),
        ("State", f["state"] + (", draft" if f["draft"] else "")),
        ("Branch", f"`{f['source_branch']}` into `{f['target_branch']}`"),
        ("Author", f["author"]), ("Reviewers", ", ".join(f["reviewers"]) or "-"),
        ("Labels", ", ".join(f["labels"]) or "-"),
        ("Approvals", f"{len(f['approvers'])} of {f['approvals_required']}"
                      + (f" ({', '.join(f['approvers'])})" if f["approvers"] else "")),
        ("Pipeline", f["pipeline"] or "-"), ("Last push", day(f["last_push"])),
        ("My last review action", day(f["my_last"])), ("Open threads", yes(f["threads_open"])),
        ("Needs rebase", yes(f["needs_rebase"])),
    ]
    if f["role"] == "author":
        rows += [("On QA branch", yes(f["on_qa"])), ("QA result for this commit", f["qa"] or "-"),
                 ("Touches migrations", yes(f["migration"]))]
    lines = [MR_START, "<!-- Generated from GitLab on every sync. Write below the end marker. -->",
             f"# {f['title']}", "", f"{f['url']}", "", "| | |", "|---|---|"]
    lines += [f"| {k} | {str(v).replace('|', chr(92) + '|')} |" for k, v in rows]
    lines.append(MR_END)
    return "\n".join(lines)


def cmd_mrs(vault, api, when=None):
    when = when or now()
    cfg = load_config(vault)
    flows = load_flows(vault)
    me = api.get("/user")
    keep = dt.timedelta(days=int(cfg.get("merged_keep_days") or 14))
    found = {}
    queries = [("author", {"author_id": me["id"]}), ("reviewer", {"reviewer_id": me["id"]}),
               ("reviewer", {"approved_by_ids[]": me["id"]})]
    for role, query in queries:
        for mr in api.get_all("/merge_requests", scope="all", state="opened", per_page=100, **query):
            found.setdefault(mr_name(mr), (role, mr))
    since = (when - keep).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for mr in api.get_all("/merge_requests", scope="all", state="merged", per_page=100,
                          author_id=me["id"], updated_after=since):
        found.setdefault(mr_name(mr), ("author", mr))

    folder = os.path.join(vault, "mrs")
    os.makedirs(folder, exist_ok=True)
    existing = {}
    for name in os.listdir(folder):
        if name.endswith(".md"):
            fm_lines, body = split_note(read(os.path.join(folder, name)))
            existing[name[:-3]] = (fm_lines, body, fm_dict(fm_lines))
    # One that was open last time and is in no list now was merged or closed
    # by someone: look it up once more to record how it ended.
    for name, (_l, _b, fm) in existing.items():
        unsettled = fm.get("state") == "opened" or (fm.get("state") == "merged" and fm.get("who") == "me")
        if name not in found and unsettled and fm.get("project_id") and fm.get("iid"):
            try:
                mr = api.get(f"/projects/{fm['project_id']}/merge_requests/{fm['iid']}")
                found[name] = (fm.get("role") or "reviewer", mr)
            except urllib.error.HTTPError:
                continue

    cache_path = os.path.join(vault, ".brain", "mrs-cache.json")
    cache = _json_file(cache_path, {})
    facts = {}
    for name, (role, mr) in found.items():
        facts[name] = mr_facts(api, mr, role, me, flows, cache, existing.get(name, ([], "", {}))[1])
        facts[name]["tickets"] = sorted(set(KEY_RE.findall(
            f"{facts[name]['source_branch']} {facts[name]['title']}".upper())))

    # Several MRs for one ticket go out in order: by the owner's "order" line,
    # or because one targets another's branch.
    mine_open = {n: f for n, f in facts.items() if f["role"] == "author" and f["state"] == "opened"}
    for name, f in mine_open.items():
        for other, g in mine_open.items():
            if other == name:
                continue
            stacked = f["target_branch"] == g["source_branch"] and f["project_id"] == g["project_id"]
            ordered = (f["order"] and g["order"] and g["order"] < f["order"]
                       and set(f["tickets"]) & set(g["tickets"]))
            if stacked or ordered:
                f["blocked_by"] = f"[[{other}]]"

    board = {"me": [], "them": [], "-": []}
    for name, f in sorted(facts.items()):
        who, what = mr_next(f, when)
        fm_lines, body, _fm = existing.get(name, ([], "", {}))
        owned = {"type": "mr", "title": f["title"], "mr": f"{f['project']}!{f['iid']}",
                 "project": f["project"], "project_id": str(f["project_id"]), "iid": str(f["iid"]),
                 "url": f["url"], "role": f["role"], "state": f["state"],
                 "draft": "true" if f["draft"] else "false", "author": f["author"],
                 "source_branch": f["source_branch"], "target_branch": f["target_branch"],
                 "tickets": f["tickets"], "sha": f["sha"][:10], "updated": f["updated"],
                 "who": who, "next": what}
        block = mr_block(f, who, what)
        s, e = body.find(MR_START), body.find(MR_END)
        if s != -1 and e > s:
            body = body[:s] + block + body[e + len(MR_END):]
        else:
            body = block + ("\n\n" + body.lstrip("\n") if body.strip() else "\n\n## Notes\n\n")
        write_if_changed(os.path.join(folder, name + ".md"),
                         render(merge_frontmatter(fm_lines, owned, set(MR_KEYS)), body))
        anchor = f["merged_at"] or (f["last_push"] if who == "them" or "again" in what else None) \
            or f["last_push"] or f["created"] or when
        if f["state"] == "merged" and when - anchor > keep and who != "me":
            continue
        if f["state"] not in ("opened", "merged"):
            continue
        age = max((when - anchor).days, 0)
        tickets = " ".join(f"[[{t}]]" for t in f["tickets"])
        line = (f"- **{what}**: [[{name}]] {tickets} {f['title']}"
                + (f" ({age}d)" if f["state"] == "opened" else "")
                + (f" by {f['author']}" if f["role"] == "reviewer" else "")
                + (f" <{f['url']}>" if f["url"] else ""))
        board[who].append((0 if f["role"] == "reviewer" else 1, what, -age, line))

    lines = ["---", "type: index", "title: Merge requests", "---", "# Merge requests", "",
             "Generated by `brain mrs` from GitLab; do not edit. Ages are days since the last push",
             "(or since it was opened)."]
    for key, title in (("me", "My move"), ("them", "Waiting on others"), ("-", "Nothing to do")):
        lines += ["", f"## {title}", ""] + ([row[3] for row in sorted(board[key])] or ["- none"])
    write_if_changed(os.path.join(vault, "indexes", "mrs.md"), "\n".join(lines) + "\n")
    os.makedirs(os.path.dirname(cache_path), exist_ok=True)
    write_if_changed(cache_path, json.dumps(cache, indent=0, sort_keys=True) + "\n")
    cmd_next(vault, quiet=True)
    cmd_pack(vault)
    print(f"mrs: {len(facts)} merge request(s): {len(board['me'])} my move, "
          f"{len(board['them'])} waiting on others")
    return facts


# ------------------------------------------------------------------- status
#
# "Where are we on X?" answered from each effort's own note: its Summary, the
# open lines under "## Waiting on" and "## Next", and "## Help wanted".

WAIT_LINE = re.compile(r"^- \[( |x|X)\] (.+)$")
OPEN_STATUSES_DONE = ("done", "dropped")


def _sections(body):
    """-> {lower-cased "## heading": [lines]} for a note body."""
    out, name = {}, None
    for line in body.splitlines():
        if line.startswith("## "):
            name = line[3:].strip().lower()
            out[name] = []
        elif name is not None:
            out[name].append(line)
    return out


def waiting_lines(lines):
    """Open "- [ ] who | since D | expected D | what" lines -> dicts."""
    out = []
    for line in lines:
        m = WAIT_LINE.match(line.strip())
        if not m or m.group(1) != " ":
            continue
        parts = [x.strip() for x in m.group(2).split("|")]
        item = {"who": parts[0], "since": "", "expected": "", "what": ""}
        for part in parts[1:]:
            word, _, rest = part.partition(" ")
            if word.lower() in ("since", "expected") and rest.strip():
                item[word.lower()] = rest.strip()
            elif part and part.lower() not in ("since", "expected"):
                item["what"] = (item["what"] + " | " + part).strip(" |")
        out.append(item)
    return out


def load_efforts(vault):
    out = []
    folder = os.path.join(vault, "efforts")
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if not name.endswith(".md"):
            continue
        fm_lines, body = split_note(read(os.path.join(folder, name)))
        fm, sec = fm_dict(fm_lines), _sections(body)
        text = lambda key: [x for x in sec.get(key, []) if x.strip()]  # noqa: E731
        out.append({
            "name": name[:-3], "title": str(fm.get("title") or name[:-3]),
            "kind": str(fm.get("kind") or "project"), "status": str(fm.get("status") or "active"),
            "started": str(fm.get("started") or ""), "target": str(fm.get("target") or ""),
            "estimate": str(fm.get("estimate") or ""),
            "summary": text("summary")[:5], "waiting": waiting_lines(sec.get("waiting on", [])),
            "next": next_lines("## Next\n" + "\n".join(sec.get("next", []))),
            "help": text("help wanted")[:5],
            "log": [x for x in text("log") if x.lstrip().startswith("- ")][:3],
        })
    return out


def _overdue(item, today):
    return bool(re.match(r"\d{4}-\d\d-\d\d$", item["expected"])) and item["expected"] < today


def effort_card(e, today, brief=False):
    """One effort as a few lines. `brief` (the index) keeps the first line of
    the summary, counts the next steps (next.md lists them) and shows one log
    line; asked for by name, the card is complete."""
    dates = ", ".join(f"{k} {e[k]}" for k in ("started", "target", "estimate") if e[k])
    lines = [f"### [[{e['name']}]] {e['title']}",
             f"{e['kind']}, {e['status']}" + (f" ({dates})" if dates else "")]
    first = e["summary"][0] if e["summary"] else ""
    lines += ([first if len(first) <= 240 else first[:237].rsplit(" ", 1)[0] + "..."] if first else []) \
        if brief else e["summary"]
    if e["waiting"]:
        lines.append("Waiting on:")
        for w in e["waiting"]:
            when = ", ".join(x for x in (f"since {w['since']}" if w["since"] else "",
                                         f"expected {w['expected']}" if w["expected"] else "no date") if x)
            late = " **overdue**" if _overdue(w, today) else ""
            lines.append(f"- {w['who']}: {w['what'] or '(no detail)'} ({when}){late}")
    else:
        lines.append("Waiting on: nothing recorded.")
    if e["next"] and brief:
        lines.append(f"Next (mine): {len(e['next'])} open, listed in next.md.")
    elif e["next"]:
        lines.append("Next (mine):")
        lines += [f"- {text}" + (f" (after {after})" if after else "") for text, after in e["next"]]
    if e["help"]:
        lines += ["Help wanted:"] + e["help"]
    if e["log"]:
        lines += ["Latest:"] + (e["log"][:1] if brief else e["log"])
    return lines


def cmd_status(vault, which="", quiet=True):
    """indexes/status.md (every open effort's card, by kind) and blockers.md
    (every open "waiting on" line, overdue first). With `which`, print the
    cards for one effort or one kind instead."""
    today = now().strftime("%Y-%m-%d")
    efforts = load_efforts(vault)
    live = [e for e in efforts if e["status"].lower() not in OPEN_STATUSES_DONE]
    lines = ["---", "type: index", "title: Status of efforts", "---", "# Status of efforts", "",
             "Generated by `brain status` from the notes under `efforts/`; do not edit.",
             "Short cards. `brain status <effort or kind>` prints the full ones."]
    for kind in sorted({e["kind"] for e in live}):
        lines += ["", f"## {kind.capitalize()} ({sum(1 for e in live if e['kind'] == kind)})"]
        for e in (x for x in live if x["kind"] == kind):
            lines += [""] + effort_card(e, today, brief=True)
    if not live:
        lines += ["", "No open efforts yet. Start one with `brain new effort <title> --kind <kind>`."]
    write_if_changed(os.path.join(vault, "indexes", "status.md"), "\n".join(lines) + "\n")

    rows = []
    for e in live:
        for w in e["waiting"]:
            rank = 0 if _overdue(w, today) else (1 if w["expected"] else 2)
            when = (f"expected {w['expected']}" + (" **overdue**" if rank == 0 else "")) if w["expected"] else "no date"
            rows.append((rank, w["expected"], e["name"],
                         f"- {w['who']}: {w['what'] or '(no detail)'} - [[{e['name']}]] {e['title']}; "
                         + (f"since {w['since']}, " if w["since"] else "") + when))
    blines = ["---", "type: index", "title: Blockers", "---", "# Blockers", "",
              "Generated by `brain status` from the `## Waiting on` lines of open efforts; do not edit.",
              "Overdue first, then by expected date; the ones with no date last.", ""]
    blines += [r[3] for r in sorted(rows)] or ["- none recorded"]
    write_if_changed(os.path.join(vault, "indexes", "blockers.md"), "\n".join(blines) + "\n")

    if which:
        key = which.lower()
        picked = [e for e in efforts if e["name"] == key or e["kind"].lower() == key.rstrip("s")
                  or e["kind"].lower() == key]
        if not picked:
            picked = [e for e in efforts if key in e["name"] or key in e["title"].lower()]
        if not picked:
            sys.exit(f"brain: no effort or kind matches {which}")
        shown = [e for e in picked if e["status"].lower() not in OPEN_STATUSES_DONE] or picked
        print("\n\n".join("\n".join(effort_card(e, today)) for e in shown))
    elif not quiet:
        print(f"status: {len(live)} open effort(s), {len(rows)} blocker(s), "
              f"{sum(1 for r in rows if r[0] == 0)} overdue")
    return live, rows


def _days(text):
    """"3w", "10d", "2m" -> days, or None."""
    m = re.match(r"\s*(\d+(?:\.\d+)?)\s*(d|w|m)", str(text).lower())
    return round(float(m.group(1)) * {"d": 1, "w": 7, "m": 30}[m.group(2)]) if m else None


def cmd_track_record(vault):
    """indexes/track-record.md: how long finished efforts took against their
    estimate, by kind: the evidence for "which of these would take less time?"."""
    rows = {}
    folder = os.path.join(vault, "efforts")
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if not name.endswith(".md"):
            continue
        fm_lines, body = split_note(read(os.path.join(folder, name)))
        fm = fm_dict(fm_lines)
        a, b = parse_ts(fm.get("started")), parse_ts(fm.get("finished"))
        if str(fm.get("status", "")).lower() != "done" or not a or not b:
            continue
        actual, est = max((b - a).days, 1), _days(fm.get("estimate") or "")
        why = next((x.strip() for x in _sections(body).get("retrospective", []) if x.strip()), "")
        over = f"{actual / est:.1f}x" if est else "-"
        rows.setdefault(str(fm.get("kind") or "project"), []).append(
            (actual, f"| [[{name[:-3]}]] {fm.get('title', '')} | {est or '-'} | {actual} | {over} | {why[:120]} |"))
    lines = ["---", "type: index", "title: Track record", "---", "# Track record", "",
             "Generated by `brain status` from finished efforts (status done, with `started` and",
             "`finished` dates); do not edit. Days are calendar days."]
    for kind, items in sorted(rows.items()):
        days = sorted(d for d, _ in items)
        lines += ["", f"## {kind.capitalize()} ({len(items)} finished; median {days[len(days) // 2]} days, "
                      f"range {days[0]}-{days[-1]})", "",
                  "| Effort | Estimate (days) | Actual (days) | Actual / estimate | What took longer |",
                  "|---|---:|---:|---:|---|"] + [row for _, row in sorted(items)]
    if not rows:
        lines += ["", "No finished efforts with both dates yet."]
    write_if_changed(os.path.join(vault, "indexes", "track-record.md"), "\n".join(lines) + "\n")
    return rows


def cmd_link_health(vault, db=None, long_chars=12000):
    """indexes/link-health.md: what in the notes needs a person's attention."""
    db = db or cmd_index(vault, quiet=True)
    notes = {p: (stem, kind, mtime, size) for p, stem, kind, mtime, size in
             db.execute("SELECT path, stem, type, mtime, size FROM notes")}
    stems = {v[0] for v in notes.values()}
    links = list(db.execute("SELECT src, dst FROM links"))
    broken = sorted({(src, dst) for src, dst in links if dst not in stems and not KEY_RE.fullmatch(dst)})
    unmirrored = sorted({dst for _src, dst in links if dst not in stems and KEY_RE.fullmatch(dst)})
    linked = {src for src, _ in links} | {p for p, v in notes.items() if v[0] in {d for _, d in links}}
    alone = sorted(p for p, v in notes.items() if p not in linked and v[1] not in ("daily", "mr", "ticket"))
    newest_in = {}
    for src, dst in links:
        if src in notes:
            newest_in[dst] = max(newest_in.get(dst, 0), notes[src][2])
    no_system, stale = [], []
    for p, (stem, kind, _mtime, _size) in sorted(notes.items()):
        if kind not in ("effort", "system"):
            continue
        fm = fm_dict(split_note(read(os.path.join(vault, p)))[0])
        if kind == "effort" and not fm.get("systems") and str(fm.get("status", "")).lower() not in OPEN_STATUSES_DONE:
            no_system.append(p)
        seen = parse_ts(fm.get("reviewed"))
        latest = newest_in.get(stem)
        if latest and (not seen or seen.timestamp() + 86400 < latest):
            when = dt.datetime.fromtimestamp(latest).strftime("%Y-%m-%d")
            stale.append(f"{p}: Summary last confirmed {str(fm.get('reviewed') or 'never')}; "
                         f"a note linking to it changed on {when}")
    long_notes = sorted(p for p, v in notes.items() if v[3] > long_chars and v[1] not in ("daily", "ticket", "mr"))
    lines = ["---", "type: index", "title: Link health", "---", "# Link health", "",
             "Generated by `brain`; do not edit. Things in the notes that need a person."]
    parts = [
        ("Summaries that may be out of date", stale),
        ("Links to notes that do not exist", [f"{src} -> [[{dst}]]" for src, dst in broken]),
        ("Open efforts that name no system", no_system),
        ("Notes linked to nothing", alone),
        (f"Notes over {long_chars:,} characters (split them?)", long_notes),
        ("Tickets mentioned but not mirrored (not assigned to me, or older than the mirror)", unmirrored),
    ]
    for title, rows in parts:
        lines += ["", f"## {title} ({len(rows)})", ""] + ([f"- {r}" for r in rows] or ["- none"])
    write_if_changed(os.path.join(vault, "indexes", "link-health.md"), "\n".join(lines) + "\n")
    return {title: rows for title, rows in parts}


# --------------------------------------------------------------------- pack
#
# One small file holding the generated views, for scheduled jobs that cannot
# reach this machine: a courier copies it to cloud storage and they read that
# instead of searching Jira, GitLab and chat for the same facts.

PACK_PARTS = [
    ("next.md", "Waiting on me"), ("requests-open.md", "Asked of me in Slack, not yet answered"),
    ("blockers.md", "Blockers (waiting on others)"),
    ("status.md", "Status of efforts"), ("mrs.md", "Merge requests"),
    ("tickets.md", "Tickets (Jira mirror)"), ("drift.md", "Where Jira and local work disagree"),
    ("proposals.md", "Proposed changes to Jira"), ("questions.md", "Questions for me"),
]
PACK_PART_LINES = 150


def cmd_pack(vault, quiet=True):
    import hashlib
    out = []
    for name, title in PACK_PARTS:
        path = os.path.join(vault, "indexes", name)
        if not os.path.exists(path):
            continue
        body = split_note(read(path))[1].strip().splitlines()
        # Drop the view's own title; keep its one-paragraph note on what it is.
        body = [x for x in body if not x.startswith("# ")]
        if len(body) > PACK_PART_LINES:
            body = body[:PACK_PART_LINES] + [f"({len(body) - PACK_PART_LINES} more line(s) in the notebook)"]
        out += [f"## {title}", ""] + [("#" + x if x.startswith("##") else x) for x in body] + [""]
    text = "\n".join(out).strip() + "\n"
    version = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
    head = ["# Brief pack", f"Version: {version}", "",
            "Made by local scripts from Jira, GitLab, local git and my own notes; no model wrote",
            "any of it. `[[name]]` is the name of a note in my notebook, not a web link. Lists",
            "are complete as of when the scripts last ran; an empty list means there is nothing.", ""]
    write_if_changed(os.path.join(vault, "indexes", "brief-pack.md"), "\n".join(head) + text)
    if not quiet:
        print(f"pack: {len(text):,} characters, version {version}")
    return version


# --------------------------------------------------------------------- next
#
# What is waiting on the owner and nobody else: the open lines under "## Next"
# in any note, and the merge requests whose next move is theirs.

NEXT_LINE = re.compile(r"^- \[ \] (.+?)(?:\s*\|\s*after\s+(.+?))?\s*$")
NEXT_FOLDERS = ("tickets", "efforts", "systems", "meetings", "decisions", "incidents", "requests", "mrs")
GITIGNORE = """\
# Rebuildable by `brain`, or raw input waiting to be processed.
.brain/
inbox/
indexes/
# Obsidian's per-machine window state.
.obsidian/workspace*.json
.trash/
"""


def next_lines(body):
    """The open task lines in a note's "## Next" section -> [(text, after)]."""
    out, inside = [], False
    for line in body.splitlines():
        if line.startswith("## "):
            inside = line.strip().lower() == "## next"
        elif inside:
            m = NEXT_LINE.match(line.strip())
            if m:
                out.append((m.group(1).strip(), (m.group(2) or "").strip()))
    return out


def cmd_next(vault, quiet=False):
    today = now().strftime("%Y-%m-%d")
    ready, later, moves = [], [], []
    for folder in NEXT_FOLDERS:
        path = os.path.join(vault, folder)
        for name in sorted(os.listdir(path)) if os.path.isdir(path) else []:
            if not name.endswith(".md"):
                continue
            fm_lines, body = split_note(read(os.path.join(path, name)))
            fm = fm_dict(fm_lines)
            stem = name[:-3]
            title = str(fm.get("title") or "")
            about = f"[[{stem}]]" + (f" {title}" if title and title != stem else "")
            if fm.get("status"):
                about += f" ({fm['status']})"
            for text, after in next_lines(body):
                if not after:
                    ready.append((stem, f"- {text} - {about}"))
                elif re.match(r"\d{4}-\d\d-\d\d$", after):
                    target = ready if after <= today else later
                    target.append((after + stem, f"- {text} - {about}; not before {after}"))
                else:
                    later.append(("9999" + stem, f"- {text} - {about}; after {after}"))
            if folder == "mrs" and fm.get("who") == "me":
                moves.append((str(fm.get("next")), f"- **{fm.get('next')}**: [[{stem}]] {title}"))
    lines = ["---", "type: index", "title: Waiting on me", "---", "# Waiting on me", "",
             "Generated by `brain next`; do not edit. Everything here is held up by me and nobody",
             "else: open lines under `## Next` in any note, and merge requests whose next move is",
             "mine. Add one with `brain next add <note> <what to do>`; tick it in the note when done."]
    for title, rows in (("Can be done now", ready), ("Not yet", later), ("Merge requests: my move", moves)):
        lines += ["", f"## {title} ({len(rows)})", ""] + ([r[1] for r in sorted(rows)] or ["- none"])
    write_if_changed(os.path.join(vault, "indexes", "next.md"), "\n".join(lines) + "\n")
    if not quiet:
        print(f"next: {len(ready)} to do now, {len(later)} not yet, {len(moves)} merge request(s) waiting on me")
    return ready, later, moves


def cmd_next_add(vault, note, text, after=""):
    """Append an open line under "## Next" in a note, found by name. A ticket
    key with no note yet gets a stub that the Jira mirror fills in later."""
    path = None
    for folder in NEXT_FOLDERS:
        for cand in (note, note.upper()):
            p = os.path.join(vault, folder, cand + ".md")
            if os.path.exists(p):
                path = p
    if not path:
        if not KEY_RE.fullmatch(note.upper()):
            sys.exit(f"brain: no note named {note}; `brain new` one first, or give a ticket key")
        key = note.upper()
        path = os.path.join(vault, "tickets", key + ".md")
        write_if_changed(path, render(["type: ticket", f"ticket: {key}", f"title: {key}"], "\n## Next\n\n## Notes\n"))
    fm_lines, body = split_note(read(path))
    line = f"- [ ] {text}" + (f" | after {after}" if after else "")
    lines = body.split("\n")
    start = next((i for i, x in enumerate(lines) if x.strip().lower() == "## next"), None)
    if start is None:
        # After the generated block if there is one, else at the top.
        ends = [i for i, x in enumerate(lines) if x.startswith("<!-- brain:") and x.rstrip().endswith(":end -->")]
        at = ends[-1] + 1 if ends else 0
        lines[at:at] = ["", "## Next", "", line]
    else:
        end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
        while end > start + 1 and not lines[end - 1].strip():
            end -= 1
        lines[end:end] = ([""] if end == start + 1 else []) + [line]
    write_if_changed(path, render(fm_lines, "\n".join(lines)))
    cmd_next(vault, quiet=True)
    print(f"added to {os.path.relpath(path, vault)}: {line}")


# --------------------------------------------------------------------- asks
#
# What people ask of the owner in Slack: direct messages and mentions from
# people (not bots), read from the Slack client's local cache. Each ask is
# one line in requests/<YYYY-MM>.md; the owner may edit a line's kind and
# close it, and the script never undoes that.

ASK_KINDS = [
    ("review", r"\breview|approv|\bmrs?\b|merge request|merge_requests|take a look at|\bprs?\b"),
    ("handoff", r"handing (this|it|off)|hand(ing)?[- ]?off|take (this|it)? ?over|taking over|reassign"),
    ("access", r"\bgrant\b|access (to|for)|add me\b|permission"),
    ("how-to", r"how (do|should|can) (i|we)\b|can i merge|batch.?shippable|after.?hours|which (branch|job)"),
    ("status", r"\bstatus\b|any update|update on|where are we|\beta\b|progress|on your plate|in prod\b"),
    ("lookup", r"can you (check|look|find|pull|see|confirm|verify)|could you (check|look|find)|look into"
               r"|find out|how many|do we have|\blogs?\b"),
    ("explain", r"how (does|do|did|is)\b|why (does|do|did|is)\b|what (is|does|do|was|are)\b|do you know"
                r"|explain|any idea|is it (possible|expected)"),
    ("decision", r"should (we|i)\b|ok(ay)? (to|if|with)|do you (want|think|prefer|agree)|thoughts\b|wdyt"),
    ("do", r"can you|could you|would you|please\b|\bpls\b|need you|are you able|mind (if|doing|taking)"),
]
ASK_LINE = re.compile(r"^- (\d{4}-\d\d-\d\d \d\d:\d\d) \| (.*?) \| (.*?) \| ([\w-]+) \| (\w+) \| (.*) <!-- (\S+) -->$")
ASK_CLOSED = ("answered", "done", "dropped")


def _slack_db(path):
    for flags in ("mode=ro", "mode=ro&immutable=1"):
        try:
            con = sqlite3.connect(f"file:{path}?{flags}", uri=True)
            con.execute("SELECT 1 FROM messages LIMIT 1")
            return con
        except sqlite3.Error:
            continue
    return None


def collect_asks(con, handles, since):
    """-> (the owner's user ids, [ask dict]) for messages after `since` (epoch seconds) sent to the
    owner by a person: any message in a DM, or one that mentions the owner."""
    marks = ",".join("?" * len(handles))
    low = [h.lower().lstrip("@") for h in handles]
    me = [r[0] for r in con.execute(
        f"SELECT id FROM users WHERE lower(name) IN ({marks}) OR lower(display_name) IN ({marks})", low + low)]
    if not me:
        return [], []
    users = {r[0]: (r[2] or r[1], r[3]) for r in con.execute("SELECT id, name, display_name, is_bot FROM users")}

    def named(m):
        return "@" + users.get(m.group(1), ("someone", 0))[0]

    mine = ",".join("?" * len(me))
    mention = " OR ".join("m.text LIKE ?" for _ in me)
    rows = con.execute(
        f"""SELECT m.ts, m.user_id, c.type, c.name, m.text, m.thread_ts, m.channel_id
            FROM messages m JOIN channels c ON c.id = m.channel_id
            WHERE CAST(m.ts AS REAL) > ? AND m.user_id NOT IN ({mine})
              AND COALESCE(m.is_deleted, 0) = 0 AND COALESCE(m.subtype, '') IN ('', 'thread_broadcast', 'file_share')
              AND (c.type IN ('dm', 'group_dm') OR {mention})
            ORDER BY CAST(m.ts AS REAL)""",
        [since, *me, *[f"%<@{u}%" for u in me]]).fetchall()
    out = []
    for ts, uid, ctype, cname, text, thread, cid in rows:
        who = users.get(uid)
        if not who or who[1]:
            continue  # apps, bots and AI teammates
        clean = re.sub(r"<@(\w+)(\|[^>]*)?>", named, text or "")
        clean = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"\2", clean)
        clean = re.sub(r"<(https?://[^>]+)>", r"\1", clean)
        clean = re.sub(r"\s+", " ", clean).replace("|", "/").replace("&amp;", "&").replace("&gt;", ">").strip()
        lower = clean.lower()
        if "?" not in clean and not re.search(ASK_KINDS[-1][1], lower):
            continue
        out.append({
            "id": f"{cid}/{ts}", "ts": float(ts), "who": who[0],
            "where": "DM" if ctype in ("dm", "group_dm") else "#" + cname,
            "kind": next((k for k, rx in ASK_KINDS if re.search(rx, lower)), "other"),
            "text": clean[:300], "channel": cid, "thread": thread, "raw_ts": ts,
        })
    return me, out


def _answered(con, ask, me):
    """Did the owner write back: in the ask's thread, or (outside a thread) in
    the same conversation within three days. Slack only; a review answered in
    GitLab, or anything answered aloud, still reads as open."""
    marks = ",".join("?" * len(me))
    cid, raw, thread = ask["channel"], ask["raw_ts"], ask["thread"]
    when = float(raw)
    if thread and thread != raw:
        q = f"SELECT 1 FROM messages WHERE channel_id=? AND thread_ts=? AND user_id IN ({marks}) AND CAST(ts AS REAL)>? LIMIT 1"
        return bool(con.execute(q, [cid, thread, *me, when]).fetchone())
    q = f"SELECT 1 FROM messages WHERE channel_id=? AND thread_ts=? AND user_id IN ({marks}) LIMIT 1"
    if con.execute(q, [cid, raw, *me]).fetchone():
        return True
    q = (f"SELECT 1 FROM messages WHERE channel_id=? AND user_id IN ({marks}) AND CAST(ts AS REAL)>? "
         "AND CAST(ts AS REAL)<? LIMIT 1")
    return bool(con.execute(q, [cid, *me, when, when + 3 * 86400]).fetchone())


def load_asks(vault):
    """-> {month: [parsed line dicts]} from requests/*.md, in file order."""
    out = {}
    folder = os.path.join(vault, "requests")
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if not re.match(r"\d{4}-\d\d\.md$", name):
            continue
        rows = []
        for line in read(os.path.join(folder, name)).splitlines():
            m = ASK_LINE.match(line)
            if m:
                rows.append(dict(zip(("when", "who", "where", "kind", "status", "text", "id"), m.groups())))
        out[name[:-3]] = rows
    return out


def cmd_asks(vault, db_path, handles, backfill_days=120, quiet=False):
    con = _slack_db(db_path) if db_path and os.path.exists(db_path) else None
    months = load_asks(vault)
    added = closed = 0
    if con is not None and handles:
        state_path = os.path.join(vault, ".brain", "asks.json")
        state = _json_file(state_path, {})
        since = float(state.get("last_ts") or (now().timestamp() - backfill_days * 86400))
        me, found = collect_asks(con, handles, since)
        if not me:
            print(f"asks: none of {', '.join(handles)} is a user in the Slack cache", file=sys.stderr)
        known = {r["id"] for rows in months.values() for r in rows}
        for ask in found:
            if ask["id"] in known:
                continue
            t = dt.datetime.fromtimestamp(ask["ts"]).astimezone()
            months.setdefault(t.strftime("%Y-%m"), []).append({
                "when": t.strftime("%Y-%m-%d %H:%M"), "who": ask["who"], "where": ask["where"],
                "kind": ask["kind"], "status": "answered" if _answered(con, ask, me) else "open",
                "text": ask["text"], "id": ask["id"]})
            added += 1
        # An open ask may have been answered since; nothing else is changed.
        cutoff = (now() - dt.timedelta(days=30)).strftime("%Y-%m-%d")
        for rows in months.values():
            for r in rows:
                if r["status"] == "open" and r["when"] >= cutoff and me:
                    cid, raw = r["id"].split("/", 1)
                    row = con.execute("SELECT thread_ts FROM messages WHERE channel_id=? AND ts=?", (cid, raw)).fetchone()
                    if row and _answered(con, {"channel": cid, "raw_ts": raw, "thread": row[0]}, me):
                        r["status"] = "answered"
                        closed += 1
        if found:
            state["last_ts"] = max(a["ts"] for a in found)
            os.makedirs(os.path.dirname(state_path), exist_ok=True)
            write_if_changed(state_path, json.dumps(state) + "\n")
        for month, rows in months.items():
            rows.sort(key=lambda r: r["when"])
            lines = ["---", "type: requests", f"title: Requests {month}", "---", f"# Requests {month}", "",
                     "What people asked of me in Slack (direct messages and mentions), one line each:",
                     "when | who | where | kind | status | text. Written by `brain asks`. You may change a",
                     "line's kind, and set its status to `done` or `dropped`; the script only ever turns",
                     "`open` into `answered`, when it sees a reply from you in Slack.", ""]
            lines += [f"- {r['when']} | {r['who']} | {r['where']} | {r['kind']} | {r['status']} | {r['text']} "
                      f"<!-- {r['id']} -->" for r in rows]
            write_if_changed(os.path.join(vault, "requests", month + ".md"), "\n".join(lines) + "\n")

    every = [r for rows in months.values() for r in rows]
    recent = (now() - dt.timedelta(days=30)).strftime("%Y-%m-%d")
    still = [r for r in every if r["status"] not in ASK_CLOSED]
    fresh = sorted((r for r in still if r["when"] >= recent), key=lambda r: r["when"], reverse=True)
    lines = ["---", "type: index", "title: Open requests", "---", "# Open requests", "",
             "Generated by `brain asks`; do not edit. Asks from the last 30 days with no reply from me",
             "in Slack. A review answered in GitLab, or anything answered aloud, still shows here: close",
             "it by setting its status to `done` in `requests/<month>.md`.", ""]
    lines += [f"- {r['when'][:10]} {r['who']} in {r['where']} ({r['kind']}): {r['text'][:200]}" for r in fresh] \
        or ["- none"]
    if len(still) > len(fresh):
        lines += ["", f"{len(still) - len(fresh)} older open ask(s) are not listed."]
    write_if_changed(os.path.join(vault, "indexes", "requests-open.md"), "\n".join(lines) + "\n")

    kinds = [k for k, _ in ASK_KINDS] + ["other"]
    by_month = {}
    for r in every:
        by_month.setdefault(r["when"][:7], {}).setdefault(r["kind"], 0)
        by_month[r["when"][:7]][r["kind"]] += 1
    lines = ["---", "type: index", "title: Request patterns", "---", "# Request patterns", "",
             "Generated by `brain asks`; do not edit. What I am asked, counted, to show what is worth",
             "writing down once or automating.", "", "## By kind and month", "",
             "| Month | " + " | ".join(kinds) + " | Total |", "|---|" + "---:|" * (len(kinds) + 1)]
    for month in sorted(by_month, reverse=True)[:12]:
        counts = [by_month[month].get(k, 0) for k in kinds]
        lines.append(f"| {month} | " + " | ".join(str(c) for c in counts) + f" | {sum(counts)} |")
    last = [r for r in every if r["when"] >= recent]
    people = {}
    for r in last:
        people.setdefault((r["who"], r["kind"]), []).append(r)
    lines += ["", "## Asked three times or more by one person, last 30 days", ""]
    lines += [f"- {who}: {kind}, {len(rows)} times" for (who, kind), rows in
              sorted(people.items(), key=lambda kv: -len(kv[1])) if len(rows) >= 3] or ["- none"]
    lines += ["", "## Questions that a written answer or a script could take, last 30 days", ""]
    lines += [f"- {r['when'][:10]} {r['who']} ({r['kind']}): {r['text'][:160]}" for r in last
              if r["kind"] in ("how-to", "explain", "lookup")][:40] or ["- none"]
    write_if_changed(os.path.join(vault, "indexes", "request-patterns.md"), "\n".join(lines) + "\n")
    if not quiet:
        src = "" if con is not None else " (no Slack cache to read; views rebuilt from the notes)"
        print(f"asks: {added} new, {closed} now answered, {len(fresh)} open in the last 30 days{src}")
    return every


# ---------------------------------------------------------------- proposals
#
# Where the mirrors disagree and the evidence points one way, a proposal;
# where it does not, a question. Nothing is ever written to Jira from here.

def cmd_proposals(vault, quiet=True):
    tickets = load_tickets(vault)
    merged, opened = {}, {}
    folder = os.path.join(vault, "mrs")
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if not name.endswith(".md"):
            continue
        fm = fm_dict(split_note(read(os.path.join(folder, name)))[0])
        if fm.get("role") != "author":
            continue
        for key in fm.get("tickets") if isinstance(fm.get("tickets"), list) else []:
            if fm.get("state") == "merged":
                merged.setdefault(key, []).append(name[:-3])
            elif fm.get("state") == "opened":
                opened.setdefault(key, []).append(name[:-3])
    proposals, questions = [], []
    for key, fm in sorted(tickets.items()):
        cat, status = fm.get("status_category"), fm.get("status", "?")
        links = lambda names: ", ".join(f"[[{n}]]" for n in names)  # noqa: E731
        if cat and cat != "done" and merged.get(key) and not opened.get(key):
            proposals.append(f"- Move [[{key}]] from {status} to Done? Every merge request of mine for it is "
                             f"merged ({links(merged[key])}) and none is open.")
        elif cat == "done" and opened.get(key):
            questions.append(f"- [[{key}]] is {status} in Jira, but {links(opened[key])} is still open: "
                             "close the merge request, or reopen the ticket?")
    for title, name, rows, empty, note in (
            ("Proposals", "proposals.md", proposals, "Nothing to propose.",
             "Changes to Jira that the evidence supports. Nothing here is applied for you."),
            ("Questions", "questions.md", questions, "No open questions.",
             "Disagreements between Jira and GitLab that need your call.")):
        lines = ["---", "type: index", f"title: {title}", "---", f"# {title}", "",
                 f"Generated by `brain proposals` from the Jira and GitLab mirrors; do not edit. {note}", ""]
        write_if_changed(os.path.join(vault, "indexes", name), "\n".join(lines + (rows or [empty])) + "\n")
    if not quiet:
        print(f"proposals: {len(proposals)} proposal(s), {len(questions)} question(s)")
    return proposals, questions


# -------------------------------------------------------------------- guide
#
# The one description of every command and view. The argument parser's help,
# `brain guide`, the block in the vault's AGENTS.md and the agent skill are
# all printed from these two tables, and `main` refuses to start if a command
# exists without an entry, so the documentation cannot fall behind the code.

COMMANDS = {
    # name: (arguments, what it does, when an agent should run it, how it normally runs)
    "context": ("<ticket key or question>", "print a size-capped pack of the notes relevant to a ticket or question",
                "before working on a ticket, or to answer a question about past work", "on demand"),
    "status": ("[effort or kind]", "print effort cards: status, waiting on, next, help wanted",
               "\"where are we on X?\", or an update on every migration, spike, project or guild", "on demand; in sync"),
    "next": ("[add <note> <text> [--after DATE]]", "list what is waiting on the owner alone, or record one such item",
             "\"what should I do next?\"; and when the owner commits to doing something later", "on demand; in sync"),
    "new": ("<type> <title> [--kind K]", "start a note (effort, system, person, meeting, decision, incident, flow)",
            "when something new needs a note; never create note files by hand", "on demand"),
    "guide": ("[--skill]", "print this guide", "to learn what `brain` can do", "on demand"),
    "sync": ("", "run everything local, in order: ingest, drift, branches, daily, asks, next, status, proposals, "
                 "pack, index", "after editing notes by hand, to refresh the views now", "every 30 minutes"),
    "mrs": ("", "mirror my GitLab merge requests and work out what each needs next, and from whom",
            "to refresh the merge-request board now", "every 10 minutes"),
    "asks": ("", "record what people asked of me in Slack (DMs and mentions) from the local Slack cache",
             "to refresh the request log now", "in sync"),
    "ingest": ("", "turn Jira JSON waiting in inbox/jira/ into ticket notes", "normally never: sync does it", "in sync"),
    "drift": ("", "report where the Jira mirror and local branches disagree", "normally never: sync does it", "in sync"),
    "branches": ("", "list local branches and worktrees that look finished or abandoned",
                 "normally never: sync does it", "in sync"),
    "daily": ("[YYYY-MM-DD ...]", "write the day's local activity (Claude Code log, WakaTime, git reflogs) as a note",
              "to rebuild a past day's note", "in sync"),
    "archive": ("<branch>... [--repo NAME] [--yes]",
                "copy a finished local branch to the remote as archive/<branch>, check it arrived, then delete "
                "the local copy; without --yes it only says what it would do",
                "only when the owner asks to clear a branch listed in branches.md; never on your own initiative",
                "on demand only"),
    "proposals": ("", "list changes to Jira the evidence supports, and disagreements that need a decision",
                  "normally never: sync does it", "in sync"),
    "pack": ("", "combine the views into one small file for scheduled jobs that cannot reach this machine",
             "normally never: sync does it", "in sync"),
    "index": ("", "refresh the full-text and link index", "normally never: context and sync do it", "in sync"),
    "usage": ("", "total the tokens spent, from Claude Code's transcripts and scheduled jobs' logs",
              "to refresh the token report now", "every 6 hours"),
    "init": ("", "create the vault's folders, templates and guide; safe to repeat", "once, for a new vault", "in sync"),
}

VIEWS = {
    # file under indexes/: (what it answers, the command that writes it)
    "next.md": ("what is waiting on the owner alone: open Next lines and merge requests that are their move", "next"),
    "status.md": ("every open effort's card, by kind", "status"),
    "blockers.md": ("everything efforts are waiting on from others, overdue first", "status"),
    "mrs.md": ("every open merge request by what it needs next: my move, waiting on others", "mrs"),
    "requests-open.md": ("what people asked in Slack in the last 30 days with no reply yet", "asks"),
    "request-patterns.md": ("what is asked, counted by kind, month and person: what to write down or automate", "asks"),
    "tickets.md": ("my Jira tickets by status", "ingest"),
    "drift.md": ("where Jira and local branches disagree", "drift"),
    "proposals.md": ("changes to Jira the evidence supports", "proposals"),
    "questions.md": ("disagreements between Jira and GitLab that need a decision", "proposals"),
    "branches.md": ("local branches and worktrees that are finished or worth a look", "branches"),
    "track-record.md": ("finished efforts: estimate against actual, by kind", "status"),
    "link-health.md": ("stale summaries, broken links, notes linked to nothing", "sync"),
    "token-usage.md": ("tokens spent by day, source and model", "usage"),
    "brief-pack.md": ("the main views in one file, for jobs that cannot reach this machine", "pack"),
}

GUIDE_START = "<!-- brain:guide:start -->"
GUIDE_END = "<!-- brain:guide:end -->"


def guide_text(skill=False):
    lines = []
    if skill:
        lines += ["---", "name: second-brain",
                  "description: The owner's work notebook. Use it before answering anything about his tickets, merge "
                  "requests, efforts, blockers, requests from colleagues or past work: run `brain context` or read "
                  "one small view instead of searching Jira, GitLab or Slack.", "---", ""]
    lines += [
        "# The `brain` command", "",
        "The notebook is plain markdown that scripts keep current. Three rules keep it cheap:", "",
        "1. Run `brain context \"<ticket key or question>\"` first. It prints a size-capped pack of the",
        "   relevant notes and lists what it left out. Open more files only if that is not enough.",
        "2. For \"what needs doing\" read one view under `indexes/`; do not read the notes behind it.",
        "3. Never read whole folders, never edit `indexes/`, never move or rename a note.", "",
        "## When you need to...", "", "| When | Run |", "|---|---|"]
    lines += [f"| {when} | `brain {name}{' ' + args if args else ''}` |"
              for name, (args, _does, when, _runs) in COMMANDS.items() if not when.startswith("normally never")]
    lines += ["", "## Views: one small file per question (in `indexes/` of the vault, `$BRAIN_DIR`)", "",
              "| File | Answers | Written by |", "|---|---|---|"]
    lines += [f"| `{name}` | {what} | `brain {by}` |" for name, (what, by) in VIEWS.items()]
    lines += ["", "## Every command", "", "| Command | Does | Runs |", "|---|---|---|"]
    lines += [f"| `brain {name}{' ' + args if args else ''}` | {does} | {runs} |"
              for name, (args, does, _when, runs) in COMMANDS.items()]
    lines += ["", "None of these calls a language model. `brain <command> --help` lists a command's options."]
    return "\n".join(lines) + "\n"


def write_guide_block(vault):
    """Keep the generated guide in the vault's AGENTS.md, between two
    markers; everything outside them is the owner's."""
    path = os.path.join(vault, "AGENTS.md")
    text = read(path) if os.path.exists(path) else VAULT_GUIDE
    block = (f"{GUIDE_START}\n<!-- Generated from the code by `brain`; edits here are overwritten. -->\n"
             f"{guide_text()}{GUIDE_END}")
    s, e = text.find(GUIDE_START), text.find(GUIDE_END)
    if s != -1 and e > s:
        text = text[:s] + block + text[e + len(GUIDE_END):]
    else:
        text = text.rstrip("\n") + "\n\n" + block + "\n"
    return write_if_changed(path, text)


# ------------------------------------------------------------------ archive
#
# The one command that changes a repository, and only when asked by name: copy
# a local branch to the remote as archive/<branch>, check it arrived, then
# delete the local copy. `brain sync` never runs it.

def _git_run(gitdir, *args, timeout=120):
    try:
        r = subprocess.run(["git", "--git-dir", gitdir, *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    return r.returncode == 0, (r.stderr or r.stdout).strip()


def cmd_archive(roots, names, repo="", yes=False, remote="origin", prefix="archive/"):
    dirs = [(label, g) for label, g in git_dirs(roots) if repo in label]
    failed = 0
    for name in names:
        ref = f"refs/heads/{name}"
        hits = [(label, g) for label, g in dirs if _git(g, "rev-parse", "--verify", "-q", ref)]
        if len(hits) != 1:
            print(f"{name}: " + ("no such local branch" if not hits else
                                 "in more than one repository; add --repo with one of: " + ", ".join(h[0] for h in hits)))
            failed += 1
            continue
        label, g = hits[0]
        sha = _git(g, "rev-parse", ref)
        why = None
        if LONG_LIVED.search(name) or name.startswith(prefix):
            why = "a long-lived branch"
        elif f"branch {ref}" in (_git(g, "worktree", "list", "--porcelain") or "").splitlines():
            why = "checked out in a folder; switch that folder to another branch first"
        elif not _git(g, "remote", "get-url", remote):
            why = f"the repository has no remote named {remote}"
        if why:
            print(f"{name} ({label}): left alone: {why}")
            failed += 1
            continue
        target = f"refs/heads/{prefix}{name}"
        if not yes:
            print(f"{name} ({label}) at {sha[:12]}: would push to {remote} as {prefix}{name}, check it arrived, "
                  f"then delete the local branch. Run again with --yes to do it.")
            continue
        # Ask the server not to start a pipeline for a branch that is only kept.
        ok, err = _git_run(g, "push", "-o", "ci.skip", remote, f"{ref}:{target}")
        if not ok and "push options" in err:
            ok, err = _git_run(g, "push", remote, f"{ref}:{target}")
        there = (_git(g, "ls-remote", remote, target) or "").split("\t")[0] if ok else ""
        if there != sha:
            print(f"{name} ({label}): NOT deleted: the copy on {remote} could not be confirmed"
                  + (f" ({err.splitlines()[-1]})" if err else ""))
            failed += 1
            continue
        ok, err = _git_run(g, "branch", "-D", name)
        if not ok:
            print(f"{name} ({label}): archived as {prefix}{name}, but the local delete failed: {err}")
            failed += 1
            continue
        print(f"{name} ({label}): archived on {remote} as {prefix}{name} at {sha[:12]} and deleted locally. "
              f"To bring it back: git fetch {remote} {prefix}{name}:{name}")
    return failed


# ---------------------------------------------------------------------- new

def cmd_new(vault, kind, title, effort_kind="project"):
    today = now().strftime("%Y-%m-%d")
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or "untitled"
    if kind in DATED_TYPES:
        slug = f"{today}-{slug}"
    path = os.path.join(vault, NOTE_TYPES[kind], slug + ".md")
    if os.path.exists(path):
        sys.exit(f"brain: {path} already exists")
    template = os.path.join(vault, "templates", kind + ".md")
    body = read(template) if os.path.exists(template) else "# {{title}}\n\n" + TEMPLATES[kind]
    if kind == "effort" and effort_kind == "spike":
        body = body.replace("## Summary\n\n", "## Summary\n\n" + SPIKE_SECTIONS, 1)
    body = body.replace("{{title}}", title).replace("{{date}}", today)
    fm = [f"type: {kind}", f"title: {fm_value(title)}", f"created: {today}"]
    if kind == "effort":
        fm += [f"kind: {effort_kind}", "status: proposed", "started:", "target:", "finished:",
               "estimate:", f"reviewed: {today}"]
    elif kind in DATED_TYPES:
        fm += [f"date: {today}"]
    elif kind == "flow":
        # How one group of repositories ships; `brain mrs` reads these fields.
        fm += ["projects: []", 'qa_branch: ""', "migration_paths: []",
               'migration_blocked_hours: ""', "merge_deploys_to: nothing", 'prod_job: ""']
        write_if_changed(path, render(fm, body))
        print(path)
        return
    elif kind == "system":
        fm += ["owners: []", "repos: []", f"reviewed: {today}"]
    fm += ["efforts: []", "systems: []", "people: []", "tickets: []"]
    write_if_changed(path, render(fm, body))
    print(path)


# --------------------------------------------------------------------- main

def main(argv=None):
    env = os.environ
    listing = "\n".join(f"  {name:10} {does}" for name, (_a, does, _w, _r) in COMMANDS.items())
    p = argparse.ArgumentParser(
        prog="brain", description=__doc__.split("\n\n")[0], epilog="commands:\n" + listing,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dir", default=env.get("BRAIN_DIR"), help="vault folder (default: $BRAIN_DIR)")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")
    sub.add_parser("init")
    for name in ("ingest", "sync"):
        s = sub.add_parser(name)
        s.add_argument("--description-chars", type=int, default=4000)
    for name in ("drift", "branches", "sync"):
        s = sub.choices[name] if name in sub.choices else sub.add_parser(name)
        s.add_argument("--roots", default=env.get("BRAIN_GIT_ROOTS", ""),
                       help="colon-separated folders holding git clones (default: $BRAIN_GIT_ROOTS)")
        s.add_argument("--stale-days", type=int, default=int(env.get("BRAIN_STALE_DAYS", "7")))
    sub.add_parser("index")
    s = sub.add_parser("context")
    s.add_argument("query", nargs="+")
    s.add_argument("--max-chars", type=int, default=12000,
                   help="cap on note text printed (about 4 characters per token)")
    s.add_argument("--limit", type=int, default=8, help="most full-text matches to add")
    for name in ("daily", "sync"):
        s = sub.choices[name] if name in sub.choices else sub.add_parser(name)
        s.add_argument("--timeline-dir", default=env.get("BRAIN_TIMELINE_DIR", ""),
                       help="the daily-timeline collectors' folder (default: $BRAIN_TIMELINE_DIR)")
    s = sub.choices["daily"]
    s.add_argument("days", nargs="*", metavar="YYYY-MM-DD", help="default: the last four days")
    s.add_argument("--roots", default=env.get("BRAIN_GIT_ROOTS", ""),
                   help="colon-separated folders holding git clones (default: $BRAIN_GIT_ROOTS)")
    s = sub.add_parser("status", help="effort cards: all open ones, one effort, or one kind")
    s.add_argument("which", nargs="?", default="", help="an effort's name, or a kind such as migration")
    sub.add_parser("pack")
    s = sub.add_parser("next", help="what is waiting on me; `next add <note> <text>` records one")
    s.add_argument("words", nargs="*", metavar="add NOTE TEXT")
    s.add_argument("--after", default="", help="earliest date (YYYY-MM-DD) or a few words")
    s = sub.add_parser("mrs")
    s.add_argument("--host-file", default=env.get("BRAIN_GITLAB_HOST_FILE", ""),
                   help="file holding the GitLab host name or API URL (default: $BRAIN_GITLAB_HOST_FILE)")
    s.add_argument("--token-file", default=env.get("BRAIN_GITLAB_TOKEN_FILE", ""),
                   help="file holding a GitLab token with read_api (default: $BRAIN_GITLAB_TOKEN_FILE)")
    s = sub.add_parser("usage")
    s.add_argument("--claude-dir",
                   default=env.get("BRAIN_CLAUDE_DIR", os.path.expanduser("~/.claude/projects")),
                   help="Claude Code's transcript folder (default: ~/.claude/projects)")
    s.add_argument("--log", action="append", default=[], metavar="LABEL=PATH",
                   help="a job's usage log (JSON lines); also $BRAIN_USAGE_LOGS, colon-separated")
    s.add_argument("--days", type=int, default=45, help="days shown in the report")
    s = sub.add_parser("asks")
    s.add_argument("--slack-db", default=env.get("BRAIN_SLACK_DB", ""),
                   help="the Slack client's cache database (default: $BRAIN_SLACK_DB)")
    s.add_argument("--handles", default=env.get("BRAIN_SLACK_HANDLES", ""),
                   help="my Slack user names, comma-separated (default: $BRAIN_SLACK_HANDLES)")
    sub.add_parser("proposals")
    s = sub.add_parser("archive")
    s.add_argument("branch", nargs="+")
    s.add_argument("--repo", default="", help="part of the repository's name, when a branch name is in several")
    s.add_argument("--yes", action="store_true", help="do it; without this, only say what would happen")
    s.add_argument("--remote", default="origin")
    s.add_argument("--roots", default=env.get("BRAIN_GIT_ROOTS", ""),
                   help="colon-separated folders holding git clones (default: $BRAIN_GIT_ROOTS)")
    s = sub.add_parser("guide")
    s.add_argument("--skill", action="store_true", help="print it as an agent skill file")
    s = sub.add_parser("new")
    s.add_argument("type", choices=sorted(NOTE_TYPES))
    s.add_argument("title", nargs="+")
    s.add_argument("--kind", choices=EFFORT_KINDS, default="project", help="for an effort")
    # The registry is the documentation: a command without an entry, or an
    # entry without a command, stops everything rather than drifting.
    if set(sub.choices) != set(COMMANDS):
        sys.exit("brain: COMMANDS and the parser disagree: "
                 + ", ".join(sorted(set(sub.choices) ^ set(COMMANDS))))
    for name, (_args, does, when, _runs) in COMMANDS.items():
        sub.choices[name].description = f"{does[0].upper()}{does[1:]}. Use it {when}."
    a = p.parse_args(argv)
    if a.cmd == "guide":
        print(guide_text(a.skill), end="")
        return
    if not a.dir:
        p.error("no vault: pass --dir or set BRAIN_DIR")
    vault = os.path.abspath(os.path.expanduser(a.dir))
    if a.cmd != "init" and a.cmd != "sync" and not os.path.isdir(vault):
        p.error(f"{vault} does not exist; run `brain init` first")
    roots = [r for r in getattr(a, "roots", "").split(":") if r]

    if a.cmd == "init":
        cmd_init(vault)
    elif a.cmd == "ingest":
        cmd_ingest(vault, a.description_chars)
    elif a.cmd == "drift":
        cmd_drift(vault, roots, a.stale_days)
    elif a.cmd == "branches":
        cmd_branches(vault, roots)
    elif a.cmd == "index":
        cmd_index(vault)
    elif a.cmd == "context":
        cmd_context(vault, " ".join(a.query), a.max_chars, a.limit)
    elif a.cmd == "daily":
        cmd_daily(vault, a.timeline_dir, roots, a.days)
    elif a.cmd == "status":
        if a.which:
            cmd_status(vault, a.which)
        else:
            cmd_status(vault, quiet=False)
            print(read(os.path.join(vault, "indexes", "status.md")).split("---\n", 2)[2], end="")
    elif a.cmd == "pack":
        cmd_pack(vault, quiet=False)
    elif a.cmd == "next":
        if a.words[:1] == ["add"]:
            if len(a.words) < 3:
                p.error("usage: brain next add <note or ticket key> <what to do> [--after DATE]")
            cmd_next_add(vault, a.words[1], " ".join(a.words[2:]), a.after)
        elif a.words:
            p.error("usage: brain next   |   brain next add <note> <what to do> [--after DATE]")
        else:
            cmd_next(vault)
            print(read(os.path.join(vault, "indexes", "next.md")).split("---\n", 2)[2], end="")
    elif a.cmd == "mrs":
        if not a.host_file or not a.token_file:
            p.error("mrs needs --host-file and --token-file (or their environment variables)")
        try:
            cmd_mrs(vault, GitLab(read(a.host_file), read(a.token_file)))
        except (OSError, urllib.error.URLError) as err:
            # Never the URL or the token: only what went wrong.
            reason = getattr(err, "reason", None) or getattr(err, "strerror", None) or type(err).__name__
            code = getattr(err, "code", "")
            sys.exit(f"brain mrs: GitLab could not be read ({code} {reason}); nothing was changed".replace("( ", "("))
    elif a.cmd == "usage":
        pairs = a.log + [x for x in env.get("BRAIN_USAGE_LOGS", "").split(":") if x]
        cmd_usage(vault, a.claude_dir, dict(x.split("=", 1) for x in pairs if "=" in x), a.days)
    elif a.cmd == "asks":
        cmd_asks(vault, a.slack_db, [h for h in a.handles.split(",") if h.strip()])
    elif a.cmd == "proposals":
        cmd_proposals(vault, quiet=False)
    elif a.cmd == "archive":
        if cmd_archive(roots, a.branch, a.repo, a.yes, a.remote):
            sys.exit(1)
    elif a.cmd == "new":
        cmd_new(vault, a.type, " ".join(a.title), a.kind)
    elif a.cmd == "sync":
        cmd_init(vault, quiet=True)
        cmd_ingest(vault, a.description_chars)
        found = scan_all_branches(roots)
        cmd_drift(vault, roots, a.stale_days, found)
        cmd_branches(vault, roots, branches=found)
        if a.timeline_dir:
            cmd_daily(vault, a.timeline_dir, roots)
        cmd_asks(vault, env.get("BRAIN_SLACK_DB", ""),
                 [h for h in env.get("BRAIN_SLACK_HANDLES", "").split(",") if h.strip()])
        cmd_proposals(vault)
        cmd_next(vault)
        cmd_status(vault, quiet=False)
        cmd_track_record(vault)
        cmd_pack(vault, quiet=False)
        cmd_link_health(vault, cmd_index(vault))


if __name__ == "__main__":
    main()
