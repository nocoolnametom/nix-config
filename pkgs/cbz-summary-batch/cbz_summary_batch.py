"""cbz-summary-batch: run build-cbz-summary over a remote CBZ library, one book at a time.

  cbz-summary-batch --config CONFIG.toml [--limit N] [--status] [--discover]

For each book in the queue (found with `find` over SSH under the configured roots):
  1. copy it here (state_dir/books/), over SSH;
  2. normalize its tags (normalize-cbz-tags, on the copy);
  3. build-cbz-summary on the copy, with the configured flags (the summary, ComicInfo.xml,
     tags, the JSON for search, the content check);
  4. record what changed in ComicInfo.xml (state_dir/report.jsonl);
  5. in "write" mode, copy the book back, only if the original is unchanged since step 1
     (another program may have edited it meanwhile), keeping its mode, then move it over the
     original in one step. In "report" mode nothing is copied back.
The copy is deleted after each book. Work folders stay (state_dir/cache), so a book that stops
part way resumes, and the JSON for search stays in state_dir/json.

Exit codes of build-cbz-summary (see its guard.py):
  3   the content check flagged the book: nothing about it is kept (its JSON, work folder and
      copy are deleted); its path and the reason are recorded with status "flagged"
  75  low memory: the book stays queued and this run stops with 75 too, for systemd to start
      it again later
Any other failure counts an attempt; after 3 the book is "failed".

Config (TOML):
  [source]
  ssh = "user@host"
  identity = "/run/secrets/..."           # SSH private key
  roots = ["/srv/library/Manga"]
  [batch]
  state_dir = "/var/lib/cbz-summary-batch"
  mode = "report"                         # or "write"
  limit = 0                               # books per run; 0: no limit
  min_free_memory_gib = 0                 # don't start a book below this
  rediscover_hours = 24
  [tools]
  build_cbz_summary = "build-cbz-summary"
  build_args = ["--write-comicinfo", ...]
  normalize_cbz_tags = "normalize-cbz-tags"   # "" to skip
  vocabulary = "..."
  rules = "..."
"""
import argparse
import datetime
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
import zipfile

EXIT_FLAGGED = 3
EXIT_LOW_MEMORY = 75
MAX_ATTEMPTS = 3


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def mem_available_gib(path="/proc/meminfo"):
    with open(path) as f:
        for line in f:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024 / 1024
    return float("inf")


class Remote:
    def __init__(self, cfg, state_dir):
        self.target = cfg["ssh"]
        self.base = ["ssh", "-F", "/dev/null", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                     "-o", "StrictHostKeyChecking=accept-new",
                     "-o", f"UserKnownHostsFile={os.path.join(state_dir, 'known_hosts')}"]
        if cfg.get("identity"):
            self.base += ["-i", cfg["identity"]]

    def run(self, script, stdin=None, stdout=None, check=True):
        return subprocess.run(self.base + [self.target, script], stdin=stdin, stdout=stdout or subprocess.PIPE,
                              stderr=subprocess.PIPE, check=check)

    def find(self, roots):
        """[(path, size, mtime)] of the .cbz files under roots (dot files skipped)."""
        script = "find " + " ".join(shlex.quote(r) for r in roots) + \
            r" -type f -name '*.cbz' ! -name '.*' -printf '%s\t%T@\t%p\0'"
        out = self.run(script).stdout.decode("utf-8", "surrogateescape")
        books = []
        for rec in out.split("\0"):
            if rec:
                size, mtime, path = rec.split("\t", 2)
                books.append((path, int(size), mtime))
        return books

    def stat(self, path):
        q = shlex.quote(path)
        out = self.run(f"find {q} -maxdepth 0 -printf '%s\\t%T@'", check=False).stdout.decode()
        size, _, mtime = out.partition("\t")
        return (int(size), mtime) if size.isdigit() else None

    def fetch(self, path, local):
        with open(local, "wb") as f:
            self.run(f"cat -- {shlex.quote(path)}", stdout=f)

    def replace(self, path, local, size, mtime):
        """Put local over path, only if path still has size and mtime. True if replaced."""
        q = shlex.quote(path)
        tmp = shlex.quote(os.path.join(os.path.dirname(path), "." + os.path.basename(path) + ".cbz-summary-batch"))
        want = shlex.quote(f"{size}\t{mtime}")
        new_size = os.path.getsize(local)
        script = (f"set -e; tmp={tmp}; trap 'rm -f \"$tmp\"' EXIT; cat > \"$tmp\"; "
                  f"[ \"$(stat -c %s \"$tmp\")\" = {new_size} ] || exit 4; "
                  f"[ \"$(find {q} -maxdepth 0 -printf '%s\\t%T@')\" = {want} ] || exit 3; "
                  f"chmod --reference={q} \"$tmp\"; mv -f \"$tmp\" {q}; trap - EXIT")
        with open(local, "rb") as f:
            r = self.run(script, stdin=f, check=False)
        if r.returncode == 3:
            return False
        if r.returncode:
            raise RuntimeError(f"copy back failed ({r.returncode}): {r.stderr.decode(errors='replace').strip()}")
        return True


SCHEMA = """CREATE TABLE IF NOT EXISTS books (
  path TEXT PRIMARY KEY, size INTEGER, mtime TEXT, status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0, note TEXT, updated TEXT);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);"""


def open_db(state_dir):
    db = sqlite3.connect(os.path.join(state_dir, "state.db"))
    db.executescript(SCHEMA)
    return db


def discover(db, remote, roots):
    found = remote.find(roots)
    new = 0
    for path, size, mtime in found:
        cur = db.execute("INSERT OR IGNORE INTO books (path, size, mtime, updated) VALUES (?, ?, ?, ?)",
                         (path, size, mtime, now()))
        new += cur.rowcount
    db.execute("INSERT OR REPLACE INTO meta VALUES ('discovered', ?)", (str(time.time()),))
    db.commit()
    log(f"discover: {len(found)} books under {', '.join(roots)}, {new} new")


def comicinfo(path):
    with zipfile.ZipFile(path) as zf:
        name = next((n for n in zf.namelist() if n.lower() == "comicinfo.xml"), None)
        return zf.read(name).decode("utf-8", "replace") if name else ""


def fields(xml):
    import xml.etree.ElementTree as ET
    if not xml:
        return {}
    return {el.tag: el.text or "" for el in ET.fromstring(xml)}


def work_folder(stderr):
    m = re.findall(r"^work folder: (.+)$", stderr, re.M)
    return m[-1] if m else None


def process(db, remote, cfg, path):
    """Handle one book. Returns its new status."""
    state, tools, mode = cfg["batch"]["state_dir"], cfg["tools"], cfg["batch"].get("mode", "report")
    books = os.path.join(state, "books")
    os.makedirs(books, exist_ok=True)
    stat = remote.stat(path)
    if stat is None:
        return "missing", "no longer on the source"
    local = os.path.join(books, os.path.basename(path))
    jpath = os.path.join(state, "json", re.sub(r"[^A-Za-z0-9._-]+", "_", path.strip("/")) + ".json")
    os.makedirs(os.path.dirname(jpath), exist_ok=True)
    env = dict(os.environ, XDG_CACHE_HOME=os.path.join(state, "cache"))
    try:
        remote.fetch(path, local)
        before = comicinfo(local)
        if tools.get("normalize_cbz_tags"):
            report = os.path.join(state, "normalize-report.tmp.jsonl")
            if os.path.exists(report):
                os.remove(report)
            r = subprocess.run([tools["normalize_cbz_tags"], "--vocabulary", tools["vocabulary"],
                                "--rules", tools["rules"], "--report", report, "--write", local],
                               capture_output=True, text=True, env=env)
            if r.returncode:
                return "error", f"normalize-cbz-tags: {r.stderr.strip()[-500:]}"
        r = subprocess.run([tools.get("build_cbz_summary", "build-cbz-summary"), "-i", local,
                            "-o", os.path.join(books, "screenplay.md"), "--json", jpath]
                           + list(tools.get("build_args") or []), stderr=subprocess.PIPE, text=True, env=env)
        sys.stderr.write(r.stderr[-4000:])
        if r.returncode == EXIT_LOW_MEMORY:
            raise SystemExit(EXIT_LOW_MEMORY)
        if r.returncode == EXIT_FLAGGED:
            why = next((ln for ln in r.stderr.splitlines() if ln.startswith("content check: FLAGGED")), "flagged")
            work = work_folder(r.stderr)
            if work and os.path.isdir(work):
                shutil.rmtree(work)
            if os.path.exists(jpath):
                os.remove(jpath)
            return "flagged", why
        if r.returncode:
            last = (r.stderr.strip().splitlines() or [""])[-1]
            return "error", f"build-cbz-summary exit {r.returncode}: {last}\n{r.stderr.strip()[-500:]}"
        after = comicinfo(local)
        old, new = fields(before), fields(after)
        changes = {k: [old.get(k, ""), v] for k, v in new.items() if old.get(k, "") != v}
        written = False
        if changes and mode == "write":
            if not remote.replace(path, local, *stat):
                return "error", "changed on the source while being processed"
            written = True
        with open(os.path.join(state, "report.jsonl"), "a") as f:
            f.write(json.dumps({"path": path, "time": now(), "mode": mode, "written": written,
                                "changes": changes}, ensure_ascii=False) + "\n")
        status = "done" if mode == "write" else "reported"
        return status, f"{len(changes)} fields changed" + (", written back" if written else "")
    finally:
        for p in (local, os.path.join(books, "screenplay.md")):
            if os.path.exists(p):
                os.remove(p)


def show_status(db):
    for status, n in db.execute("SELECT status, count(*) FROM books GROUP BY status ORDER BY 2 DESC"):
        print(f"{n:7} {status}")
    for path, note in db.execute("SELECT path, note FROM books WHERE status IN ('flagged', 'failed') ORDER BY path"):
        print(f"  {path}\n      {note}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="cbz-summary-batch", description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--limit", type=int, help="books this run (overrides [batch] limit)")
    ap.add_argument("--status", action="store_true", help="show the queue and exit")
    ap.add_argument("--discover", action="store_true", help="look for new books now, then exit")
    a = ap.parse_args(argv)
    with open(a.config, "rb") as f:
        cfg = tomllib.load(f)
    batch = cfg.setdefault("batch", {})
    state = batch.setdefault("state_dir", "/var/lib/cbz-summary-batch")
    cfg.setdefault("tools", {})
    os.makedirs(state, exist_ok=True)
    db = open_db(state)
    if a.status:
        show_status(db)
        return 0
    remote = Remote(cfg["source"], state)
    last = db.execute("SELECT value FROM meta WHERE key = 'discovered'").fetchone()
    if a.discover or not last or time.time() - float(last[0]) > 3600 * float(batch.get("rediscover_hours", 24)):
        discover(db, remote, cfg["source"]["roots"])
        if a.discover:
            return 0
    mode = batch.get("mode", "report")
    todo = ("pending", "reported") if mode == "write" else ("pending",)
    limit = a.limit if a.limit is not None else int(batch.get("limit") or 0)
    min_free = float(batch.get("min_free_memory_gib") or 0)
    count = 0
    while not limit or count < limit:
        row = db.execute(f"SELECT path, attempts FROM books WHERE status IN ({','.join('?' * len(todo))}) "
                         "ORDER BY path LIMIT 1", todo).fetchone()
        if not row:
            log("queue empty")
            break
        if min_free and mem_available_gib() < min_free:
            log(f"stopping: less than {min_free} GiB of memory available; the queue is kept")
            return EXIT_LOW_MEMORY
        path, attempts = row
        log(f"== {path}")
        t0 = time.time()
        try:
            status, note = process(db, remote, cfg, path)
        except SystemExit as e:
            if e.code == EXIT_LOW_MEMORY:
                log("stopping: build-cbz-summary ran low on memory; the book stays queued")
                return EXIT_LOW_MEMORY
            raise
        except (OSError, RuntimeError, subprocess.SubprocessError, zipfile.BadZipFile) as e:
            status, note = "error", f"{type(e).__name__}: {e}"
        if status == "error":
            attempts += 1
            status = "failed" if attempts >= MAX_ATTEMPTS else "pending"
        db.execute("UPDATE books SET status = ?, attempts = ?, note = ?, updated = ? WHERE path = ?",
                   (status, attempts, note, now(), path))
        db.commit()
        log(f"   {status} in {time.time() - t0:.0f}s: {note}")
        count += 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
