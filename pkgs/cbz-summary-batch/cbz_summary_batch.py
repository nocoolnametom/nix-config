"""cbz-summary-batch: run build-cbz-summary over a remote CBZ library, one book at a time.

  cbz-summary-batch --config CONFIG.toml [--stage magiv|screenplay] [--limit N]
  cbz-summary-batch --config CONFIG.toml --status | --discover | --sync | --move-root OLD NEW
  cbz-summary-batch --config CONFIG.toml [--stage magiv|screenplay] [--limit N] [--no-upload]

Two stages, each its own process (they share the queue, state_dir/state.db):
  magiv       Magiv3 only (build-cbz-summary --magi-only, on a GPU if magiv_args say so): the
              book's .magiv/BOOK.json and, in write mode, its Magiv completion tag.
              Fast; it runs ahead of the other stage.
  screenplay  (the default) books whose Magiv3 stage is done: normalize the tags
              (normalize-cbz-tags), then build-cbz-summary with the configured flags (the
              screenplay and summary, ComicInfo.xml, tags, the content check), reusing the
              .magiv file. Writes .screenplay/BOOK.json and .md, records what changed in
              ComicInfo.xml (state_dir/report.jsonl) and, in "write" mode, copies the book back
              only if the original is unchanged since it was fetched (another program may have
              edited it meanwhile), keeping its mode, then moves it over the original in one step.

Sidecars (see build-cbz-summary's sidecar.py) live beside each book in the library, so they
travel with it. Here they are kept in a mirror of the library's folders (state_dir/mirror), and
each stage works on a copy of the book fetched into that mirror, so build-cbz-summary --sidecars
reads and writes the mirror directly. Before a book, the library's sidecars for it are fetched
into the mirror (the library wins, unless the mirror has changes not yet uploaded); after it, the
mirror's are compared with the library's, and with sidecars = "write" the differences are
uploaded (a temporary file, then a rename; a new folder copies the book folder's mode, a new file
the book's mode). With "dry-run" nothing is uploaded: state_dir/sidecars-dry-run.jsonl lists what
would be, and the book is marked unsynced. Every run with "write" first uploads what earlier runs
left unsynced; --sync does only that. --no-upload makes one run a dry run for sidecars whatever
the config says: it uploads nothing, neither what earlier runs left nor its own.

Exit codes of build-cbz-summary (see its guard.py):
  3   the content check flagged the book: its JSON, work folder, copy and sidecars are deleted.
      In write mode only the Flagged tag is added to the original archive; earlier metadata,
      including any Magiv tag, is preserved. Its path and the reason are recorded with
      status "flagged", and the magiv stage skips it. Every flag is also added to
      state_dir/flagged.jsonl (date, path, reason), which keeps it after the book is queued again
  75  low memory, or the model server unreachable through every retry: the book stays queued
      and this run stops with 75 too, for systemd to start it again later (resuming the pages
      already done)
Any other failure counts an attempt; after 3 the book is "failed" (in that stage).

Config (TOML):
  [source]
  ssh = "user@host"
  identity = "/run/secrets/..."           # SSH private key
  roots = ["/srv/library/Manga"]
  [batch]
  state_dir = "/var/lib/cbz-summary-batch"
  mode = "report"                         # or "write": copy changed books back
  sidecars = "dry-run"                    # or "write": upload sidecars to the library
  limit = 0                               # books per run; 0: no limit
  min_free_memory_gib = 0                 # don't start a book below this
  min_free_gpu_gib = 0                    # magiv stage: nor below this much free GPU memory
  rediscover_hours = 24
  [tools]
  build_cbz_summary = "build-cbz-summary"
  build_args = ["--write-comicinfo", ...] # screenplay stage
  magiv_args = ["--device", "gpu"]        # magiv stage
  normalize_cbz_tags = "normalize-cbz-tags"   # "" to skip
  vocabulary = "..."
  rules = "..."
"""
import argparse
import datetime
import glob
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
import tomllib
import zipfile

EXIT_FLAGGED = 3
EXIT_LOW_MEMORY = 75
MAX_ATTEMPTS = 3
STAGES = ("magiv", "screenplay")
# The sidecar files of a book, relative to its folder (as build-cbz-summary's sidecar.paths).
SIDECARS = ((".magiv", ".json"), (".screenplay", ".json"), (".screenplay", ".md"))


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


def gpu_free_gib(drm="/sys/class/drm"):
    """Free GPU memory: the most any amdgpu has free in VRAM or GTT, but GTT is system memory
    (on unified-memory machines its total can exceed the RAM), so no more than MemAvailable.
    Infinite without an amdgpu."""
    best = None
    for dev in glob.glob(os.path.join(drm, "card*", "device")):
        try:
            vram, gtt = [(int(open(os.path.join(dev, f"mem_info_{k}_total")).read())
                          - int(open(os.path.join(dev, f"mem_info_{k}_used")).read())) / 2 ** 30
                         for k in ("vram", "gtt")]
        except (OSError, ValueError):
            continue
        free = max(vram, min(gtt, mem_available_gib()))
        best = free if best is None else max(best, free)
    return float("inf") if best is None else best


def sidecar_names(path):
    """The book's sidecar files, relative to its folder."""
    stem = os.path.splitext(os.path.basename(path))[0]
    return [f"{d}/{stem}{ext}" for d, ext in SIDECARS]


class Remote:
    def __init__(self, cfg, state_dir):
        self.target = cfg["ssh"]
        self.base = ["ssh", "-F", "/dev/null", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                     "-o", "StrictHostKeyChecking=accept-new",
                     "-o", f"UserKnownHostsFile={os.path.join(state_dir, 'known_hosts')}"]
        if cfg.get("identity"):
            self.base += ["-i", cfg["identity"]]

    def run(self, script, stdin=None, stdout=None, check=True, input=None):
        return subprocess.run(self.base + [self.target, script], stdin=stdin, stdout=stdout or subprocess.PIPE,
                              stderr=subprocess.PIPE, check=check, input=input)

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

    def sidecars(self, path):
        """{name: bytes} of the book's sidecar files that exist in the library."""
        names = " ".join(shlex.quote(n) for n in sidecar_names(path))
        script = (f"cd {shlex.quote(os.path.dirname(path))} || exit 0; set --; "
                  f"for f in {names}; do [ -f \"$f\" ] && set -- \"$@\" \"$f\"; done; "
                  "[ $# -eq 0 ] || exec tar -cf - -- \"$@\"")
        out = self.run(script).stdout
        if not out:
            return {}
        with tarfile.open(fileobj=io.BytesIO(out)) as tf:
            return {m.name: tf.extractfile(m).read() for m in tf.getmembers() if m.isfile()}

    def put(self, path, name, data):
        """Write data to the book's sidecar file name (a temporary file, then a rename). A new
        folder gets the book folder's mode (so a setgid folder's group carries over), the file
        the book's."""
        folder = os.path.dirname(path)
        target = os.path.join(folder, name)
        d = os.path.dirname(target)
        tmp = shlex.quote(os.path.join(d, "." + os.path.basename(target) + ".cbz-summary-batch"))
        script = (f"set -e; d={shlex.quote(d)}; tmp={tmp}; "
                  f"if [ ! -d \"$d\" ]; then mkdir -- \"$d\"; chmod --reference={shlex.quote(folder)} -- \"$d\"; fi; "
                  f"trap 'rm -f \"$tmp\"' EXIT; cat > \"$tmp\"; "
                  f"[ \"$(stat -c %s \"$tmp\")\" = {len(data)} ] || exit 4; "
                  f"chmod --reference={shlex.quote(path)} \"$tmp\"; mv -f \"$tmp\" {shlex.quote(target)}; trap - EXIT")
        r = self.run(script, input=data, check=False)
        if r.returncode:
            raise RuntimeError(f"upload of {name} failed ({r.returncode}): {r.stderr.decode(errors='replace').strip()}")

    def delete(self, path, names):
        """Delete the book's sidecar files names, then their folders if empty."""
        folder = os.path.dirname(path)
        files = " ".join(shlex.quote(os.path.join(folder, n)) for n in names)
        dirs = " ".join(shlex.quote(os.path.join(folder, d)) for d in sorted({n.split("/")[0] for n in names}))
        self.run(f"rm -f -- {files}; rmdir -- {dirs} 2>/dev/null; true")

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
# Stage state, unsynced sidecars, and requeue progress (1: clear work, 2: already cleared).
COLUMNS = {"magiv": "TEXT NOT NULL DEFAULT 'pending'", "magiv_attempts": "INTEGER NOT NULL DEFAULT 0",
           "magiv_note": "TEXT", "unsynced": "INTEGER NOT NULL DEFAULT 0",
           "redo": "INTEGER NOT NULL DEFAULT 0"}


def open_db(state_dir):
    # Both stages use it at once: WAL, and wait for the other's writes.
    db = sqlite3.connect(os.path.join(state_dir, "state.db"), timeout=300)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    have = {row[1] for row in db.execute("PRAGMA table_info(books)")}
    for name, decl in COLUMNS.items():
        if name not in have:
            db.execute(f"ALTER TABLE books ADD COLUMN {name} {decl}")
            if name == "magiv":  # a queue from before the stages: no Magiv3 for books set aside
                db.execute("UPDATE books SET magiv = 'skipped' WHERE status = 'flagged'")
                db.execute("UPDATE books SET magiv = 'missing' WHERE status = 'missing'")
    db.commit()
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


def json_path(state, path):
    """Where the book's JSON goes: its library path as one file name. A name past the file
    system's 255 bytes keeps its start and ends in a hash of the whole path instead."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", path.strip("/"))
    if len(name) + len(".json") > 255:
        name = name[:200] + "-" + hashlib.sha1(path.encode()).hexdigest()[:16]
    return os.path.join(state, "json", name + ".json")


def work_folder(stderr):
    m = re.findall(r"^work folder: (.+)$", stderr, re.M)
    return m[-1] if m else None


class Mirror:
    """The sidecars kept here, under state_dir/mirror/<the book's path in the library>."""

    def __init__(self, db, remote, cfg):
        self.db, self.remote = db, remote
        self.state = cfg["batch"]["state_dir"]
        self.root = os.path.join(self.state, "mirror")
        self.upload = cfg["batch"].get("sidecars", "dry-run") == "write"

    def book(self, path):
        """Where the book's copy goes, beside its mirrored sidecars."""
        return os.path.join(self.root, path.lstrip("/"))

    def local(self, path):
        folder = os.path.dirname(self.book(path))
        out = {}
        for name in sidecar_names(path):
            p = os.path.join(folder, name)
            if os.path.isfile(p):
                with open(p, "rb") as f:
                    out[name] = f.read()
        return out

    def unsynced(self, path):
        row = self.db.execute("SELECT unsynced FROM books WHERE path = ?", (path,)).fetchone()
        return bool(row and row[0])

    def pull(self, path):
        """Bring the library's sidecars for the book here; returns them. The library wins,
        unless this mirror has changes not yet uploaded (then only missing files come)."""
        theirs = self.remote.sidecars(path)
        folder = os.path.dirname(self.book(path))
        keep = self.unsynced(path)
        mine = self.local(path)
        for name in sidecar_names(path):
            p = os.path.join(folder, name)
            if name in theirs and (not keep or name not in mine):
                if mine.get(name) != theirs[name]:
                    os.makedirs(os.path.dirname(p), exist_ok=True)
                    with open(p, "wb") as f:
                        f.write(theirs[name])
            elif name not in theirs and not keep and name in mine:
                os.remove(p)
        return theirs

    def push(self, path, theirs=None):
        """Make the library's sidecars for the book match this mirror (with sidecars = "write";
        otherwise list what would change and mark the book unsynced). Returns the changes."""
        if theirs is None:
            theirs = self.remote.sidecars(path)
        mine = self.local(path)
        changes = [("put", n, len(d)) for n, d in mine.items() if theirs.get(n) != d]
        changes += [("delete", n, 0) for n in theirs if n not in mine]
        if changes and self.upload:
            for action, name, _ in changes:
                if action == "put":
                    self.remote.put(path, name, mine[name])
            gone = [n for a, n, _ in changes if a == "delete"]
            if gone:
                self.remote.delete(path, gone)
        elif changes:
            with open(os.path.join(self.state, "sidecars-dry-run.jsonl"), "a") as f:
                for action, name, size in changes:
                    f.write(json.dumps({"time": now(), "book": path, "action": action,
                                        "file": os.path.join(os.path.dirname(path), name), "bytes": size},
                                       ensure_ascii=False) + "\n")
        self.db.execute("UPDATE books SET unsynced = ? WHERE path = ?", (int(bool(changes) and not self.upload), path))
        self.db.commit()
        return changes

    def forget(self, path):
        """Delete the book's mirrored sidecars (a flagged book keeps nothing)."""
        folder = os.path.dirname(self.book(path))
        for name in sidecar_names(path):
            p = os.path.join(folder, name)
            if os.path.exists(p):
                os.remove(p)

    def sync(self):
        """Upload what earlier runs left unsynced (only with sidecars = "write")."""
        if not self.upload:
            return 0
        paths = [r[0] for r in self.db.execute("SELECT path FROM books WHERE unsynced = 1 AND redo = 0 ORDER BY path")]
        for path in paths:
            changes = self.push(path)
            log(f"synced {path}: {', '.join(f'{a} {n}' for a, n, _ in changes) or 'already the same'}")
        return len(paths)


def run_tool(cmd, env):
    r = subprocess.run(cmd, stderr=subprocess.PIPE, text=True, env=env)
    sys.stderr.write(r.stderr[-4000:])
    if r.returncode == EXIT_LOW_MEMORY:
        raise SystemExit(EXIT_LOW_MEMORY)
    return r


def failure(r):
    last = (r.stderr.strip().splitlines() or [""])[-1]
    return "error", f"build-cbz-summary exit {r.returncode}: {last}\n{r.stderr.strip()[-500:]}"


def process_magiv(db, remote, mirror, cfg, path):
    """The magiv stage for one book. Returns its new magiv status and a note."""
    state, tools = cfg["batch"]["state_dir"], cfg["tools"]
    stat = remote.stat(path)
    if stat is None:
        return "missing", "no longer on the source"
    local = mirror.book(path)
    os.makedirs(os.path.dirname(local), exist_ok=True)
    env = dict(os.environ, XDG_CACHE_HOME=os.path.join(state, "cache"))
    try:
        remote.fetch(path, local)
        theirs = mirror.pull(path)
        before = comicinfo(local)
        r = run_tool([tools.get("build_cbz_summary", "build-cbz-summary"), "-i", local, "--magi-only", "--sidecars",
                      "--write-comicinfo"]
                     + list(tools.get("magiv_args") or []), env)
        work = work_folder(r.stderr)
        if work and os.path.isdir(work):  # the sidecar has it all; the other stage starts from that
            shutil.rmtree(work)
        if r.returncode:
            return failure(r)
        if sidecar_names(path)[0] not in mirror.local(path):
            return "error", "build-cbz-summary wrote no .magiv file"
        after = comicinfo(local)
        old, new = fields(before), fields(after)
        info_changes = {k: [old.get(k, ""), v] for k, v in new.items() if old.get(k, "") != v}
        written = False
        if info_changes and cfg["batch"].get("mode", "report") == "write":
            if not remote.replace(path, local, *stat):
                return "error", "changed on the source while being processed"
            written = True
        changes = mirror.push(path, theirs)
        with open(os.path.join(state, "report.jsonl"), "a") as f:
            f.write(json.dumps({"path": path, "time": now(), "stage": "magiv",
                                "mode": cfg["batch"].get("mode", "report"), "written": written,
                                "changes": info_changes, "sidecars": [f"{a} {n}" for a, n, _ in changes],
                                "sidecars_uploaded": mirror.upload}, ensure_ascii=False) + "\n")
        return "done", "sidecar " + ("unchanged" if not changes else "uploaded" if mirror.upload else "not uploaded (dry run)")
    finally:
        if os.path.exists(local):
            os.remove(local)


def process(db, remote, mirror, cfg, path):
    """The screenplay stage for one book. Returns its new status and a note."""
    state, tools, mode = cfg["batch"]["state_dir"], cfg["tools"], cfg["batch"].get("mode", "report")
    books = os.path.join(state, "books")
    os.makedirs(books, exist_ok=True)
    stat = remote.stat(path)
    if stat is None:
        return "missing", "no longer on the source"
    local = mirror.book(path)
    os.makedirs(os.path.dirname(local), exist_ok=True)
    jpath = json_path(state, path)
    os.makedirs(os.path.dirname(jpath), exist_ok=True)
    env = dict(os.environ, XDG_CACHE_HOME=os.path.join(state, "cache"))
    try:
        remote.fetch(path, local)
        theirs = mirror.pull(path)
        redo = db.execute("SELECT redo FROM books WHERE path = ?", (path,)).fetchone()[0]
        if redo:
            folder = os.path.dirname(local)
            for name in sidecar_names(path)[1:]:
                if os.path.exists(os.path.join(folder, name)):
                    os.remove(os.path.join(folder, name))
        if redo == 1:
            r = run_tool([tools.get("build_cbz_summary", "build-cbz-summary"), "-i", local, "--discard-work"], env)
            if r.returncode:
                return failure(r)
            db.execute("UPDATE books SET redo = 2 WHERE path = ?", (path,))
            db.commit()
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
        r = run_tool([tools.get("build_cbz_summary", "build-cbz-summary"), "-i", local, "--sidecars",
                      "-o", os.path.join(books, "screenplay.md"), "--json", jpath]
                     + list(tools.get("build_args") or []), env)
        if r.returncode == EXIT_FLAGGED:
            why = next((ln for ln in r.stderr.splitlines() if ln.startswith("content check: FLAGGED")), "flagged")
            work = work_folder(r.stderr)
            if work and os.path.isdir(work):
                shutil.rmtree(work)
            if os.path.exists(jpath):
                os.remove(jpath)
            # Normalization touched the working copy; mark a fresh copy of the original instead.
            if remote.stat(path) != stat:
                db.execute("UPDATE books SET redo = 1 WHERE path = ?", (path,))
                db.commit()
                return "error", f"{why}; changed on the source while being processed"
            remote.fetch(path, local)
            if remote.stat(path) != stat:
                db.execute("UPDATE books SET redo = 1 WHERE path = ?", (path,))
                db.commit()
                return "error", f"{why}; changed on the source while being processed"
            r = run_tool([tools.get("build_cbz_summary", "build-cbz-summary"), "-i", local, "--mark-flagged"], env)
            if r.returncode:
                return failure(r)
            old, new = fields(before), fields(comicinfo(local))
            info_changes = {k: [old.get(k, ""), v] for k, v in new.items() if old.get(k, "") != v}
            written = False
            if info_changes and mode == "write":
                if not remote.replace(path, local, *stat):
                    db.execute("UPDATE books SET redo = 1 WHERE path = ?", (path,))
                    db.commit()
                    return "error", f"{why}; changed on the source while being processed"
                written = True
            elif remote.stat(path) != stat:
                db.execute("UPDATE books SET redo = 1 WHERE path = ?", (path,))
                db.commit()
                return "error", f"{why}; changed on the source while being processed"
            mirror.forget(path)
            sidecars = mirror.push(path, theirs)
            with open(os.path.join(state, "report.jsonl"), "a") as f:
                f.write(json.dumps({"path": path, "time": now(), "status": "flagged", "mode": mode,
                                    "written": written, "changes": info_changes,
                                    "sidecars": [f"{a} {n}" for a, n, _ in sidecars],
                                    "sidecars_uploaded": mirror.upload}, ensure_ascii=False) + "\n")
            # Kept apart from the queue, for review: a book queued again keeps its entry.
            with open(os.path.join(state, "flagged.jsonl"), "a") as f:
                f.write(json.dumps({"date": now(), "path": path, "reason": why}, ensure_ascii=False) + "\n")
            db.execute("UPDATE books SET redo = 0 WHERE path = ?", (path,))
            db.commit()
            return "flagged", why
        if r.returncode:
            return failure(r)
        after = comicinfo(local)
        old, new = fields(before), fields(after)
        changes = {k: [old.get(k, ""), v] for k, v in new.items() if old.get(k, "") != v}
        written = False
        if changes and mode == "write":
            if not remote.replace(path, local, *stat):
                return "error", "changed on the source while being processed"
            written = True
        sidecars = mirror.push(path, theirs)
        with open(os.path.join(state, "report.jsonl"), "a") as f:
            f.write(json.dumps({"path": path, "time": now(), "mode": mode, "written": written,
                                "changes": changes, "sidecars": [f"{a} {n}" for a, n, _ in sidecars],
                                "sidecars_uploaded": mirror.upload}, ensure_ascii=False) + "\n")
        db.execute("UPDATE books SET redo = 0 WHERE path = ?", (path,))
        db.commit()
        status = "done" if mode == "write" else "reported"
        return status, f"{len(changes)} fields changed" + (", written back" if written else "")
    finally:
        for p in (local, os.path.join(books, "screenplay.md")):
            if os.path.exists(p):
                os.remove(p)


def show_status(db, state):
    for col, title in (("magiv", "magiv stage"), ("status", "screenplay stage")):
        print(f"{title}:")
        for status, n in db.execute(f"SELECT {col}, count(*) FROM books GROUP BY 1 ORDER BY 2 DESC"):
            print(f"{n:7} {status}")
    n = db.execute("SELECT count(*) FROM books WHERE unsynced = 1").fetchone()[0]
    print(f"{n:7} books with sidecars not yet uploaded")
    for path, note in db.execute("SELECT path, note FROM books WHERE status IN ('flagged', 'failed') "
                                 "UNION ALL SELECT path, magiv_note FROM books WHERE magiv = 'failed' ORDER BY 1"):
        print(f"  {path}\n      {note}")
    flags = os.path.join(state, "flagged.jsonl")
    if os.path.exists(flags):
        with open(flags) as f:
            n = sum(1 for _ in f)
        print(f"every flag so far, books queued again included: {flags} ({n})")


def requeue(db, state, paths):
    """Queue books again for the screenplay stage (a flagged or failed one, or a finished one to
    redo): their mirrored screenplay sidecars go, and the work folder is cleared when processing
    starts, so nothing earlier is reused;
    a book without its Magiv3 output (a flagged one) goes back to the magiv stage too. The
    library is not touched: the next run's upload replaces the book's sidecars there."""
    for path in paths:
        row = db.execute("SELECT status, magiv FROM books WHERE path = ?", (path,)).fetchone()
        if not row:
            log(f"not in the queue: {path} (give the path as cbz-summary-batch-status shows it)")
            return 2
    for path in paths:
        status, magiv = db.execute("SELECT status, magiv FROM books WHERE path = ?", (path,)).fetchone()
        folder = os.path.dirname(os.path.join(state, "mirror", path.lstrip("/")))
        for name in sidecar_names(path)[1:]:
            if os.path.exists(os.path.join(folder, name)):
                os.remove(os.path.join(folder, name))
        has_magiv = os.path.exists(os.path.join(folder, sidecar_names(path)[0]))
        again = magiv if magiv == "done" and has_magiv else "pending"
        db.execute("UPDATE books SET status = 'pending', attempts = 0, redo = 1, magiv = ?, magiv_attempts = "
                   "CASE WHEN ? = 'pending' THEN 0 ELSE magiv_attempts END, note = ?, updated = ? WHERE path = ?",
                   (again, again, f"queued again by hand (was {status})", now(), path))
        log(f"queued again (was {status}; magiv stage: {again}): {path}")
    db.commit()
    return 0


def move_root(db, old, new):
    old, new = old.rstrip("/"), new.rstrip("/")
    cur = db.execute("UPDATE books SET path = ? || substr(path, ?) WHERE substr(path, 1, ?) = ?",
                     (new, len(old) + 1, len(old) + 1, old + "/"))
    db.commit()
    log(f"moved {cur.rowcount} books from {old} to {new}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="cbz-summary-batch", description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--stage", choices=STAGES, default="screenplay", help="which stage to run (default screenplay)")
    ap.add_argument("--limit", type=int, help="books this run (overrides [batch] limit)")
    ap.add_argument("--status", action="store_true", help="show the queue and exit")
    ap.add_argument("--discover", action="store_true", help="look for new books now, then exit")
    ap.add_argument("--sync", action="store_true", help="upload sidecars earlier runs left unsynced, then exit")
    ap.add_argument("--no-upload", action="store_true",
                    help='upload no sidecars this run (as sidecars = "dry-run"): they stay listed and unsynced')
    ap.add_argument("--requeue", nargs="+", metavar="PATH",
                    help="queue these books again (flagged, failed or finished; paths as --status shows "
                         "them), dropping mirrored screenplay sidecars and clearing work when processed")
    ap.add_argument("--move-root", nargs=2, metavar=("OLD", "NEW"),
                    help="the library moved: rename the queue's paths under OLD to NEW, then exit")
    a = ap.parse_args(argv)
    if a.sync and a.no_upload:
        ap.error("--sync uploads; it cannot go with --no-upload")
    with open(a.config, "rb") as f:
        cfg = tomllib.load(f)
    batch = cfg.setdefault("batch", {})
    if a.no_upload:
        batch["sidecars"] = "dry-run"
    state = batch.setdefault("state_dir", "/var/lib/cbz-summary-batch")
    cfg.setdefault("tools", {})
    os.makedirs(state, exist_ok=True)
    db = open_db(state)
    if a.status:
        show_status(db, state)
        return 0
    if a.move_root:
        move_root(db, *a.move_root)
        return 0
    if a.requeue:
        return requeue(db, state, a.requeue)
    remote = Remote(cfg["source"], state)
    mirror = Mirror(db, remote, cfg)
    if a.sync:
        if not mirror.upload:
            log('sidecars = "dry-run": nothing is uploaded')
        mirror.sync()
        return 0
    last = db.execute("SELECT value FROM meta WHERE key = 'discovered'").fetchone()
    if a.discover or not last or time.time() - float(last[0]) > 3600 * float(batch.get("rediscover_hours", 24)):
        discover(db, remote, cfg["source"]["roots"])
        if a.discover:
            return 0
    mirror.sync()
    mode = batch.get("mode", "report")
    if a.stage == "magiv":
        col, attempts_col, note_col, todo, extra = "magiv", "magiv_attempts", "magiv_note", ("pending",), ""
        step = process_magiv
    else:
        col, attempts_col, note_col = "status", "attempts", "note"
        todo = ("pending", "reported") if mode == "write" else ("pending",)
        extra, step = " AND magiv = 'done'", process
    limit = a.limit if a.limit is not None else int(batch.get("limit") or 0)
    min_free = float(batch.get("min_free_memory_gib") or 0)
    min_gpu = float(batch.get("min_free_gpu_gib") or 0) if a.stage == "magiv" else 0
    count = 0
    while not limit or count < limit:
        row = db.execute(f"SELECT path, {attempts_col} FROM books WHERE {col} IN ({','.join('?' * len(todo))})"
                         f"{extra} ORDER BY path LIMIT 1", todo).fetchone()
        if not row:
            log("queue empty")
            break
        if min_free and mem_available_gib() < min_free:
            log(f"stopping: less than {min_free} GiB of memory available; the queue is kept")
            return EXIT_LOW_MEMORY
        if min_gpu and gpu_free_gib() < min_gpu:
            log(f"stopping: less than {min_gpu} GiB of GPU memory free; the queue is kept")
            return EXIT_LOW_MEMORY
        path, attempts = row
        log(f"== [{a.stage}] {path}")
        t0 = time.time()
        try:
            status, note = step(db, remote, mirror, cfg, path)
        except SystemExit as e:
            if e.code == EXIT_LOW_MEMORY:
                log("stopping: build-cbz-summary ran low on memory or lost the model server; the book stays queued")
                return EXIT_LOW_MEMORY
            raise
        except (OSError, RuntimeError, subprocess.SubprocessError, zipfile.BadZipFile, tarfile.TarError) as e:
            status, note = "error", f"{type(e).__name__}: {e}"
        if status == "error":
            attempts += 1
            status = "failed" if attempts >= MAX_ATTEMPTS else "pending"
        db.execute(f"UPDATE books SET {col} = ?, {attempts_col} = ?, {note_col} = ?, updated = ? WHERE path = ?",
                   (status, attempts, note, now(), path))
        if status == "missing":
            db.execute("UPDATE books SET status = 'missing', magiv = 'missing' WHERE path = ?", (path,))
        elif status == "flagged":
            db.execute("UPDATE books SET magiv = 'skipped' WHERE path = ?", (path,))
        db.commit()
        log(f"   {status} in {time.time() - t0:.0f}s: {note}")
        count += 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
