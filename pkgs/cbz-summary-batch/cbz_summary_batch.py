"""cbz-summary-batch: run build-cbz-summary over a remote CBZ library.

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
Both stages reserve each book on the library host until its queue status is committed. A
reservation survives disconnects and crashes: an abandoned one needs manual investigation
and removal. A busy book stays queued without using an attempt, and the run goes on with other
folders. Being stopped (SIGTERM) is not a crash: the book's tool is ended, the reservation
released and the book stays queued; its finished pages are kept. The service manager must
signal this process alone (systemd's KillMode=mixed), so that a copy to the library that has
begun can finish first.

Several processes may run the screenplay stage on one state_dir, to use a model server that
answers two requests faster than one after the other: the first as above, each further one
with --worker 2, 3, ... (these only read books; looking for new ones, uploading what is left
and queuing what is out of date is the first one's). They never work in one folder at once,
because its chapters share .series-cast and are read in order.

The screenplay stage does not pass --series-cast unless [tools] series_cast = true, and picks the
next book in chapter order within each folder (c02 before c10) so the shared .series-cast
registry sees earlier chapters first. That registry is pulled and uploaded with the sidecars;
a book's pull never deletes it, because the next chapter in the same folder still needs it.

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
  3   the content check flagged the book for review. Its generated summary and sidecars are
      retained; in write mode the summary and Flagged tag are copied back. Its path and reason
      are recorded with status "flagged" and in state_dir/flagged.jsonl. A flagged book can be
      requeued for a later recheck; nothing here deletes the book.
  75  low memory, or the model server unreachable through every retry: the book stays queued
      and this run stops with 75 too, for systemd to start it again later (resuming the pages
      already done)
Any other failure counts an attempt; after 3 the book is "failed" (in that stage).

Config (TOML):
  [source]
  ssh = "user@host"
  identity = "/run/secrets/..."           # SSH private key
  roots = ["/srv/library/Manga"]
  lock_dir = "/var/lib/cbz-summary-batch-locks"
  [batch]
  state_dir = "/var/lib/cbz-summary-batch"
  mode = "report"                         # or "write": copy changed books back
  sidecars = "dry-run"                    # or "write": upload sidecars to the library
  limit = 0                               # books per run; 0: no limit
  min_free_memory_gib = 0                 # don't start a book below this
  min_free_gpu_gib = 0                    # magiv stage: nor below this much free GPU memory
  max_ahead = 0                           # magiv stage: end once this many books wait for the
                                          # screenplay stage (a timer starts it again); 0: no limit
  rediscover_hours = 24
  [tools]
  build_cbz_summary = "build-cbz-summary"
  build_args = ["--write-comicinfo", ...] # screenplay stage
  series_cast = false                     # true: pass --series-cast
  refresh = []                            # parts to make again when what they were made with changed:
                                          # "magiv", "pages", "summary", "check", "tags", "names" (see
                                          # build-cbz-summary --versions) and "rules" (normalize-cbz-tags)
  inputs = {}                             # where the settings came from ({name = commit}): only noted
  second_pass = false                     # true, with series_cast: when a folder's last book is read, record
                                          # what each person is called and look again for the
                                          # people still without a name
  magiv_args = ["--device", "gpu"]        # magiv stage
  normalize_cbz_tags = "normalize-cbz-tags"   # "" to skip
  vocabulary = "..."
  rules = "..."
"""
import argparse
import contextlib
import datetime
import fcntl
import glob
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import time
import tomllib
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import book_lock  # noqa: E402

EXIT_FLAGGED = 3
EXIT_LOW_MEMORY = 75
MAX_ATTEMPTS = 3
SSH_FAILED = 255  # ssh's own exit code when the connection fails or drops
OFFLINE_RETRY_S = 30
OFFLINE_MAX_S = 3600
LOCK_RETRY_S = 30
STAGES = ("magiv", "screenplay")
# The sidecar files of a book, relative to its folder (as build-cbz-summary's sidecar.paths).
SIDECARS = ((".magiv", ".json"), (".screenplay", ".json"), (".screenplay", ".md"))


class Stopping(SystemExit):
    """Asked to stop (SIGTERM). Code 0, so that the service does not count as failed."""

    def __init__(self):
        super().__init__(0)


STOP = {"asked": False, "holds": 0}


def ask_to_stop(*_):
    STOP["asked"] = True
    if not STOP["holds"]:
        raise Stopping()


@contextlib.contextmanager
def finish_first():
    """Put off a stop until the block is done."""
    STOP["holds"] += 1
    try:
        yield
    finally:
        STOP["holds"] -= 1
    if STOP["asked"] and not STOP["holds"]:
        raise Stopping()


class Folders:
    """Which library folder each process works in: a lock on one byte of one file for each, which the
    kernel drops when the process ends, however it ends."""

    def __init__(self, state, stage):
        self.file = open(os.path.join(state, f"folders-{stage}.lock"), "a")

    def _lock(self, how, folder):
        at = int(hashlib.sha256(os.fsencode(folder)).hexdigest()[:12], 16)
        fcntl.lockf(self.file, how, 1, at, os.SEEK_SET)

    def take(self, folder):
        try:
            self._lock(fcntl.LOCK_EX | fcntl.LOCK_NB, folder)
        except (BlockingIOError, PermissionError):
            return False
        return True

    def give(self, folder):
        self._lock(fcntl.LOCK_UN, folder)


def append_line(path, record):
    """One line of JSON in one write: several processes add to these files."""
    data = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8", "surrogateescape")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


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


def chapter_sort_key(path):
    """Natural path order, so chapter 2 is read before chapter 10 and a subfolder stays
    where the path puts it (not after every later sibling in the parent)."""
    parts = re.split(r"(\d+)", path.casefold())
    return [(int(p) if p.isdigit() else p) for p in parts]


def next_book(rows, skip=()):
    """The next of the pending rows of (path, attempts, stale parts) outside the folders in skip:
    finished books that only need their text judged again (quick), then those to be read again,
    then new ones; each in chapter order."""
    rows = [row for row in rows if os.path.dirname(row[0]) not in skip]

    def turn(row):
        stale = set((row[2] or "").split(",")) - {""} if len(row) > 2 else set()
        return 2 if not stale else 1 if stale & {"magiv", "pages"} else 0
    return min(rows, key=lambda row: (turn(row), chapter_sort_key(row[0]))) if rows else None


def _series_local_wins(local_path, remote_bytes):
    """Keep a mirror registry that is at least as new as the library's copy.

    Crop files the mirror already has are kept: a dry run has not uploaded them, and
    replacing one would drop a chapter the next book still needs."""
    if not local_path.endswith(".json"):
        return True
    try:
        local = json.loads(open(local_path).read())
        remote = json.loads(remote_bytes.decode())
    except (OSError, ValueError):
        return True
    return (local.get("date") or "") >= (remote.get("date") or "")


class Remote:
    def __init__(self, cfg, state_dir):
        self.target = cfg["ssh"]
        self.lock_dir = cfg.get("lock_dir", book_lock.DEFAULT_DIR)
        self.base = ["ssh", "-F", "/dev/null", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                     "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=15",
                     "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
                     "-o", f"UserKnownHostsFile={os.path.join(state_dir, 'known_hosts')}"]
        if cfg.get("identity"):
            self.base += ["-i", cfg["identity"]]

    def acquire_book(self, path, stage):
        lock = book_lock.reservation(self.lock_dir, path, stage)
        result = self.run(book_lock.acquire_script(lock), check=False)
        return lock if book_lock.acquired(result) else None

    def release_book(self, lock):
        book_lock.released(self.run(book_lock.release_script(lock), check=False))

    def run(self, script, stdin=None, stdout=None, check=True, input=None):
        """Run script on the library's host. While the host cannot be reached, wait and try
        again (from the start of stdin and stdout, which are files); after OFFLINE_MAX_S stop
        as for low memory, so that no book is blamed for it. A script that has begun is not
        interrupted by a stop, so the host is never left working on a book that was released."""
        with finish_first():
            return self._run(script, stdin, stdout, check, input)

    def _run(self, script, stdin, stdout, check, input):
        start = time.monotonic()
        waiting = False
        while True:
            r = subprocess.run(self.base + [self.target, script], stdin=stdin, stdout=stdout or subprocess.PIPE,
                               stderr=subprocess.PIPE, input=input)
            if r.returncode != SSH_FAILED:
                break
            why = r.stderr.decode(errors="replace").strip()
            if STOP["asked"]:
                raise Stopping()
            if time.monotonic() - start >= OFFLINE_MAX_S:
                log(f"library host still unreachable: {why}")
                raise SystemExit(EXIT_LOW_MEMORY)
            if not waiting:
                log(f"library host unreachable, waiting for it: {why}")
                waiting = True
            time.sleep(OFFLINE_RETRY_S)
            if stdin:
                stdin.seek(0)
            if stdout:
                stdout.seek(0)
                stdout.truncate()
        if waiting:
            log("library host reachable again")
        if check:
            r.check_returncode()
        return r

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
        """(size, mtime), or None only if the library's host says the book is not there."""
        q = shlex.quote(path)
        out = self.run(f"[ -e {q} ] || {{ echo gone; exit 0; }}; find {q} -maxdepth 0 -printf '%s\\t%T@'").stdout.decode()
        if out == "gone\n":
            return None
        size, _, mtime = out.partition("\t")
        if not size.isdigit():
            raise RuntimeError(f"unexpected answer about the book: {out!r}")
        return int(size), mtime

    def fetch(self, path, local):
        with open(local, "wb") as f:
            self.run(f"cat -- {shlex.quote(path)}", stdout=f)

    def sidecars(self, path):
        """{name: bytes} of the book's sidecar files that exist in the library."""
        names = " ".join(shlex.quote(n) for n in sidecar_names(path))
        # .series-cast is shared by every chapter in the folder. Include it so a later
        # machine can continue the registry; missing directory is not an error.
        script = (f"cd {shlex.quote(os.path.dirname(path))} || exit 0; set --; "
                  f"for f in {names}; do [ -f \"$f\" ] && set -- \"$@\" \"$f\"; done; "
                  "if [ -d .series-cast ]; then "
                  "while IFS= read -r f; do set -- \"$@\" \"$f\"; done "
                  "< <(find .series-cast -type f ! -name '*.tmp' ! -name '.*'); fi; "
                  "[ $# -eq 0 ] || exec tar -cf - -- \"$@\"")
        out = self.run(script).stdout
        if not out:
            return {}
        with tarfile.open(fileobj=io.BytesIO(out)) as tf:
            return {m.name: tf.extractfile(m).read() for m in tf.getmembers() if m.isfile()}

    def sibling_screenplays(self, path, have):
        """{name: bytes} of the .screenplay files of every chapter in the book's folder, except
        the names in have."""
        folder = shlex.quote(os.path.dirname(path))
        out = self.run(f"cd {folder} || exit 0; [ -d .screenplay ] || exit 0; "
                       "find .screenplay -maxdepth 1 -type f ! -name '.*' "
                       "\\( -name '*.json' -o -name '*.md' \\) -print0").stdout.decode()
        names = [n for n in out.split("\0") if n and n not in have]
        found = {}
        for i in range(0, len(names), 50):
            files = " ".join(shlex.quote(n) for n in names[i:i + 50])
            data = self.run(f"cd {folder} && exec tar -cf - -- {files}").stdout
            with tarfile.open(fileobj=io.BytesIO(data)) as tf:
                found.update({m.name: tf.extractfile(m).read() for m in tf.getmembers() if m.isfile()})
        return found

    def put(self, path, name, data):
        """Write data to the book's sidecar file name (a temporary file, then a rename). A new
        folder gets the book folder's mode (so a setgid folder's group carries over), the file
        the book's."""
        folder = os.path.dirname(path)
        target = os.path.join(folder, name)
        d = os.path.dirname(target)
        tmp = shlex.quote(os.path.join(d, "." + os.path.basename(target) + ".cbz-summary-batch"))
        # mkdir only creates the last level, so .series-cast/crops/<key>/ fails when crops/ is new.
        # An array, not a word-split string: a series key can contain spaces.
        script = (f"set -e; d={shlex.quote(d)}; tmp={tmp}; book={shlex.quote(folder)}; "
                  f"rest=$d; chain=(); "
                  f"while [ ! -d \"$rest\" ]; do chain=(\"$rest\" \"${{chain[@]}}\"); rest=$(dirname \"$rest\"); done; "
                  f"for one in \"${{chain[@]}}\"; do mkdir -- \"$one\"; chmod --reference=\"$book\" -- \"$one\"; done; "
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
           "redo": "INTEGER NOT NULL DEFAULT 0",
           # What the finished parts were made with (JSON), and the parts found out of date.
           "made": "TEXT", "stale": "TEXT"}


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
    """Queue the library's new books, and again those marked missing that are there after all
    (the library can be away for a while: 11,566 books were marked within an hour on 2026-12-22)."""
    found = remote.find(roots)
    new = back = 0
    for path, size, mtime in found:
        cur = db.execute("INSERT OR IGNORE INTO books (path, size, mtime, updated) VALUES (?, ?, ?, ?)",
                         (path, size, mtime, now()))
        new += cur.rowcount
        if not cur.rowcount:
            back += db.execute("UPDATE books SET status = 'pending', attempts = 0, note = NULL, magiv = 'pending', "
                               "magiv_attempts = 0, magiv_note = NULL, updated = ? WHERE path = ? AND status = 'missing'",
                               (now(), path)).rowcount
    db.execute("INSERT OR REPLACE INTO meta VALUES ('discovered', ?)", (str(time.time()),))
    db.commit()
    log(f"discover: {len(found)} books under {', '.join(roots)}, {new} new, {back} back from missing")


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
        self._pull_series_cast(path, theirs)
        return theirs

    def pull_siblings(self, path):
        """Bring here the finished screenplays of the book's folder that this mirror lacks, so
        --series-cast can link chapters read earlier (or on another machine)."""
        folder = os.path.dirname(self.book(path))
        sp = os.path.join(folder, ".screenplay")
        have = {f".screenplay/{n}" for n in os.listdir(sp)} if os.path.isdir(sp) else set()
        have |= set(sidecar_names(path))
        for name, data in self.remote.sibling_screenplays(path, have).items():
            os.makedirs(sp, exist_ok=True)
            with open(os.path.join(folder, name), "wb") as f:
                f.write(data)

    def _local_series_cast(self, path):
        """{.series-cast relative path: bytes} already in the mirror for this book's folder."""
        folder = os.path.dirname(self.book(path))
        root = os.path.join(folder, ".series-cast")
        out = {}
        if not os.path.isdir(root):
            return out
        for dirpath, _, files in os.walk(root):
            for name in files:
                if name.endswith(".tmp") or name.startswith(".") or name == "pending-uploads.txt":
                    continue
                full = os.path.join(dirpath, name)
                with open(full, "rb") as f:
                    out[os.path.relpath(full, folder)] = f.read()
        return out

    def _pending_uploads(self, path):
        """Screenplays an earlier chapter's backfill rewrote, so this push uploads them too."""
        folder = os.path.dirname(self.book(path))
        note = os.path.join(folder, ".series-cast", "pending-uploads.txt")
        out = {}
        if not os.path.isfile(note):
            return out
        for rel in open(note):
            rel = rel.strip()
            full = os.path.join(folder, rel)
            if rel and os.path.isfile(full) and not rel.endswith(".txt"):
                with open(full, "rb") as f:
                    out[rel] = f.read()
        return out

    def _pull_series_cast(self, path, theirs):
        """Copy a remote registry in only when the mirror does not already have a newer one.

        Never delete the local registry because this book’s remote listing lacks it: the
        previous chapter in the same folder may have just written it, and a dry run has
        not uploaded it yet."""
        folder = os.path.dirname(self.book(path))
        for name, data in theirs.items():
            if not name.startswith(".series-cast/"):
                continue
            dest = os.path.join(folder, name)
            if os.path.isfile(dest) and _series_local_wins(dest, data):
                continue
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            if not os.path.isfile(dest) or open(dest, "rb").read() != data:
                with open(dest, "wb") as f:
                    f.write(data)

    def push(self, path, theirs=None):
        """Make the library's sidecars for the book match this mirror (with sidecars = "write";
        otherwise list what would change and mark the book unsynced). Returns the changes."""
        if theirs is None:
            theirs = self.remote.sidecars(path)
        mine = self.local(path)
        mine.update(self._local_series_cast(path))
        mine.update(self._pending_uploads(path))
        changes = [("put", n, len(d)) for n, d in mine.items() if theirs.get(n) != d]
        # A shared registry is not removed because one book’s listing does not name a file.
        changes += [("delete", n, 0) for n in theirs
                    if n not in mine and not n.startswith(".series-cast/")]
        if changes and self.upload:
            for action, name, _ in changes:
                if action == "put":
                    self.remote.put(path, name, mine[name])
            gone = [n for a, n, _ in changes if a == "delete"]
            if gone:
                self.remote.delete(path, gone)
            note = os.path.join(os.path.dirname(self.book(path)), ".series-cast", "pending-uploads.txt")
            if os.path.isfile(note):
                os.remove(note)  # everything it listed is uploaded now
        elif changes:
            with open(os.path.join(self.state, "sidecars-dry-run.jsonl"), "a") as f:
                for action, name, size in changes:
                    f.write(json.dumps({"time": now(), "book": path, "action": action,
                                        "file": os.path.join(os.path.dirname(path), name), "bytes": size},
                                       ensure_ascii=False) + "\n")
        self.db.execute("UPDATE books SET unsynced = ? WHERE path = ?", (int(bool(changes) and not self.upload), path))
        self.db.commit()
        return changes

    def sync(self, folders=None):
        """Upload what earlier runs left unsynced (only with sidecars = "write"), except in folders
        another process works in."""
        if not self.upload:
            return 0
        paths = [r[0] for r in self.db.execute("SELECT path FROM books WHERE unsynced = 1 AND redo = 0 ORDER BY path")]
        for path in paths:
            folder = os.path.dirname(path)
            if folders and not folders.take(folder):
                continue
            try:
                changes = self.push(path)
            finally:
                if folders:
                    folders.give(folder)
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


def flag_reason(r):
    return next((ln for ln in r.stderr.splitlines() if ln.startswith("content check: FLAGGED")), "flagged")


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
        append_line(os.path.join(state, "report.jsonl"),
                    {"path": path, "time": now(), "stage": "magiv",
                     "mode": cfg["batch"].get("mode", "report"), "written": written,
                     "changes": info_changes, "sidecars": [f"{a} {n}" for a, n, _ in changes],
                     "sidecars_uploaded": mirror.upload})
        return "done", "sidecar " + ("unchanged" if not changes else "uploaded" if mirror.upload else "not uploaded (dry run)")
    finally:
        if os.path.exists(local):
            os.remove(local)


def process(db, remote, mirror, cfg, path):
    """The screenplay stage for one book. Returns its new status and a note."""
    state, tools, mode = cfg["batch"]["state_dir"], cfg["tools"], cfg["batch"].get("mode", "report")
    books = os.path.join(state, "books")
    own = f"-{cfg['worker']}" if cfg.get("worker", 1) > 1 else ""  # this process's temporary files
    readable = os.path.join(books, f"screenplay{own}.md")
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
            report = os.path.join(state, f"normalize-report{own}.tmp.jsonl")
            if os.path.exists(report):
                os.remove(report)
            r = subprocess.run([tools["normalize_cbz_tags"], "--vocabulary", tools["vocabulary"],
                                "--rules", tools["rules"], "--report", report, "--write", local],
                               capture_output=True, text=True, env=env)
            if r.returncode:
                return "error", f"normalize-cbz-tags: {r.stderr.strip()[-500:]}"
        cmd = [tools.get("build_cbz_summary", "build-cbz-summary"), "-i", local, "--sidecars",
               "-o", readable, "--json", jpath]
        cmd += list(tools.get("build_args") or [])
        if tools.get("series_cast", False) and "--series-cast" not in cmd:
            cmd.append("--series-cast")
            mirror.pull_siblings(path)
        if tools.get("refresh"):
            cmd.append("--refresh")
        for name, value in (tools.get("inputs") or {}).items():
            cmd += ["--record-input", f"{name}={value}"]
        r = run_tool(cmd, env)
        flagged = r.returncode == EXIT_FLAGGED
        if r.returncode and not flagged:
            return failure(r)
        if flagged and (not os.path.isfile(jpath) or sidecar_names(path)[1] not in mirror.local(path)):
            return "error", "flagged book has no review summary"
        after = comicinfo(local)
        old, new = fields(before), fields(after)
        changes = {k: [old.get(k, ""), v] for k, v in new.items() if old.get(k, "") != v}
        written = False
        if changes and mode == "write":
            if not remote.replace(path, local, *stat):
                if flagged:
                    db.execute("UPDATE books SET redo = 1 WHERE path = ?", (path,))
                    db.commit()
                return "error", "changed on the source while being processed"
            written = True
        elif flagged and remote.stat(path) != stat:
            db.execute("UPDATE books SET redo = 1 WHERE path = ?", (path,))
            db.commit()
            return "error", "changed on the source while being processed"
        sidecars = mirror.push(path, theirs)
        append_line(os.path.join(state, "report.jsonl"),
                    {"path": path, "time": now(), "mode": mode, "written": written,
                     **({"status": "flagged"} if flagged else {}),
                     "changes": changes, "sidecars": [f"{a} {n}" for a, n, _ in sidecars],
                     "sidecars_uploaded": mirror.upload})
        if flagged:
            why = flag_reason(r)
            append_line(os.path.join(state, "flagged.jsonl"), {"date": now(), "path": path, "reason": why})
        made = dict(sidecar_made_with(mirror, path), **{k: v for k, v in cfg.get("now_with", {}).items() if k == "rules"})
        db.execute("UPDATE books SET redo = 0, stale = NULL, made = ? WHERE path = ?", (json.dumps(made), path))
        db.commit()
        if flagged:
            return "flagged", why
        if tools.get("series_cast", False) and tools.get("second_pass", False):
            db.execute("INSERT OR REPLACE INTO meta VALUES (?, '0')", ("second_pass:" + os.path.dirname(path),))
            db.commit()
        status = "done" if mode == "write" else "reported"
        return status, f"{len(changes)} fields changed" + (", written back" if written else "")
    finally:
        for p in (local, readable):
            if os.path.exists(p):
                os.remove(p)


def versions(cfg):
    """{part: what it would be made with now} for the parts of [tools] refresh."""
    tools = cfg["tools"]
    if not tools.get("refresh"):
        return {}
    r = subprocess.run([tools.get("build_cbz_summary", "build-cbz-summary"), "--versions",
                        *(tools.get("build_args") or [])], capture_output=True, text=True,
                       env=dict(os.environ, XDG_CACHE_HOME=os.path.join(cfg["batch"]["state_dir"], "cache")))
    if r.returncode:
        raise RuntimeError(f"build-cbz-summary --versions: {r.stderr.strip()[-300:]}")
    now = json.loads(r.stdout)
    if tools.get("normalize_cbz_tags"):
        h = hashlib.sha256()
        for path in (tools["rules"], tools["vocabulary"]):
            with open(path, "rb") as f:
                h.update(f.read())
        now["rules"] = h.hexdigest()[:12]
    return {part: v for part, v in now.items() if part in tools["refresh"] and v}


def made_with(db, mirror, path):
    """What a finished book's parts were made with: from the queue, or its sidecar here. Nothing for
    one from before this was kept, so all of it counts as out of date."""
    row = db.execute("SELECT made FROM books WHERE path = ?", (path,)).fetchone()
    return json.loads(row[0]) if row and row[0] else sidecar_made_with(mirror, path)


def sidecar_made_with(mirror, path):
    """What the book's sidecar here says it was made with."""
    try:
        with open(os.path.join(os.path.dirname(mirror.book(path)), sidecar_names(path)[1])) as f:
            return json.load(f).get("made_with") or {}
    except (OSError, ValueError):
        return {}


def queue_stale(db, mirror, cfg, now_with):
    """Queue the finished books again whose parts were made with something else than now. Their saved
    output stays in the library until the new one replaces it. Books that failed or are missing are
    left alone, and so are flagged ones: only a person clears a flag, not another reading. Returns
    how many."""
    parts = [p for p in now_with if p != "names"]
    count = 0
    for path, in db.execute("SELECT path FROM books WHERE status = 'done' AND magiv = 'done'").fetchall():
        have = made_with(db, mirror, path)
        # An older sidecar does not say which detection it used, but the .magiv file does, and
        # build-cbz-summary runs the detector again by itself when that file is no longer right.
        stale = [p for p in parts if have.get(p) != now_with[p] and (p != "magiv" or have.get(p))]
        if not stale:
            continue
        db.execute("UPDATE books SET status = 'pending', attempts = 0, stale = ?, made = ?, updated = ? WHERE path = ?",
                   (",".join(stale), json.dumps(have), now(), path))
        if "magiv" in stale:
            db.execute("UPDATE books SET magiv = 'pending', magiv_attempts = 0 WHERE path = ?", (path,))
        count += 1
    if now_with.get("names"):
        # What people are called is asked per folder: only of folders that had it done before.
        for key, value in db.execute("SELECT key, value FROM meta WHERE key LIKE 'names:%'").fetchall():
            if value != now_with["names"]:
                db.execute("INSERT OR IGNORE INTO meta VALUES (?, '0')", ("second_pass:" + key.split(":", 1)[1],))
    db.commit()
    if count:
        log(f"out of date: {count} finished book(s) queued again (--status says why)")
    return count


def second_pass_due(db, todo, skip=()):
    """A finished book of a folder (not in skip) that waits for its second pass and has nothing left to
    read, or None. A book whose Magiv3 stage failed or that is missing is not waited for."""
    for (key,) in db.execute("SELECT key FROM meta WHERE key LIKE 'second_pass:%' ORDER BY key").fetchall():
        folder = key.split(":", 1)[1]
        if folder in skip:
            continue
        rows = [r for r in db.execute("SELECT path, status, magiv FROM books WHERE substr(path, 1, ?) = ?",
                                      (len(folder) + 1, folder + "/")) if os.path.dirname(r[0]) == folder]
        if any(status in todo and magiv in ("pending", "done") for _, status, magiv in rows):
            continue
        done = sorted((p for p, status, _ in rows if status in ("done", "reported")), key=chapter_sort_key)
        if done:
            return done[-1]
        db.execute("DELETE FROM meta WHERE key = ?", (key,))
        db.commit()
    return None


def second_pass(db, mirror, cfg, path):
    """Run it for path's folder in the mirror and upload what it changed. A failure is tried
    again, three times in all; the books stay finished either way."""
    key = "second_pass:" + os.path.dirname(path)
    tools, state = cfg["tools"], cfg["batch"]["state_dir"]
    log(f"== [second pass] {os.path.dirname(path)}")
    cmd = [tools.get("build_cbz_summary", "build-cbz-summary"), "--series-cast-second-pass",
           os.path.dirname(mirror.book(path)), *(tools.get("second_pass_args") or [])]
    try:
        r = run_tool(cmd, dict(os.environ, XDG_CACHE_HOME=os.path.join(state, "cache")))
        ok = r.returncode == 0
        if ok:
            mirror.push(path)
    except (OSError, RuntimeError, subprocess.SubprocessError, tarfile.TarError) as e:
        log(f"   {type(e).__name__}: {e}")
        ok = False
    tries = int(db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()[0]) + 1
    if ok and cfg.get("now_with", {}).get("names"):
        db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", ("names:" + os.path.dirname(path), cfg["now_with"]["names"]))
    if ok or tries >= MAX_ATTEMPTS:
        db.execute("DELETE FROM meta WHERE key = ?", (key,))
    else:
        db.execute("UPDATE meta SET value = ? WHERE key = ?", (str(tries), key))
    db.commit()
    log("   done" if ok else f"   failed (try {tries})")
    if ok and "summary" in cfg.get("now_with", {}):
        queue_renamed(db, mirror, cfg, os.path.dirname(path))
    return ok


def queue_renamed(db, mirror, cfg, folder):
    """Queue the folder's finished books whose people got other names: the second pass took the note of
    what made the story summary out of their sidecars. That summary and the names in
    ComicInfo.xml are written again; no page is read. At most twice for a book and one way of finding names."""
    for path, in db.execute("SELECT path FROM books WHERE status = 'done' AND magiv = 'done' AND substr(path, 1, ?) = ?",
                            (len(folder) + 1, folder + "/")).fetchall():
        have, now_with = sidecar_made_with(mirror, path), cfg["now_with"]
        if os.path.dirname(path) != folder or not have.get("pages") or have.get("summary"):
            continue
        key, way = "renamed:" + path, now_with.get("names") or ""
        row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        seen, n = (row[0].split(" ") + ["0"])[:2] if row else (way, "0")
        n = int(n) if seen == way else 0
        if n >= 2:
            continue
        db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, f"{way} {n + 1}"))
        db.execute("UPDATE books SET status = 'pending', attempts = 0, stale = 'summary', updated = ? WHERE path = ?", (now(), path))
        log(f"   other names in {os.path.basename(path)}: its summary is written again")
    db.commit()


def show_status(db, state):
    for col, title in (("magiv", "magiv stage"), ("status", "screenplay stage")):
        print(f"{title}:")
        for status, n in db.execute(f"SELECT {col}, count(*) FROM books GROUP BY 1 ORDER BY 2 DESC"):
            print(f"{n:7} {status}")
    for parts, n in db.execute("SELECT stale, count(*) FROM books WHERE stale IS NOT NULL AND status = 'pending' "
                               "GROUP BY 1 ORDER BY 2 DESC"):
        print(f"{n:7} of the pending were finished before and are out of date: {parts}")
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
    """Queue books again for the screenplay stage (a flagged, failed or finished one): their
    mirrored screenplay sidecars go, and the work folder is cleared when processing
    starts, so nothing earlier is reused;
    a book without its Magiv3 output goes back to the magiv stage too. The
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
    for (key,) in db.execute("SELECT key FROM meta WHERE key LIKE 'second_pass:%'").fetchall():
        folder = key.split(":", 1)[1]
        if folder == old or folder.startswith(old + "/"):
            db.execute("UPDATE OR REPLACE meta SET key = ? WHERE key = ?", ("second_pass:" + new + folder[len(old):], key))
    db.commit()
    log(f"moved {cur.rowcount} books from {old} to {new}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="cbz-summary-batch", description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--stage", choices=STAGES, default="screenplay", help="which stage to run (default screenplay)")
    ap.add_argument("--limit", type=int, help="books this run (overrides [batch] limit)")
    ap.add_argument("--worker", type=int, default=1, metavar="N",
                    help="screenplay stage: 2 and up only read books, beside the process without this")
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
    if a.worker < 1 or (a.worker > 1 and a.stage != "screenplay"):
        ap.error("--worker N is for the screenplay stage, N at least 1")
    with open(a.config, "rb") as f:
        cfg = tomllib.load(f)
    batch = cfg.setdefault("batch", {})
    if a.no_upload:
        batch["sidecars"] = "dry-run"
    state = batch.setdefault("state_dir", "/var/lib/cbz-summary-batch")
    cfg.setdefault("tools", {})
    cfg["worker"] = a.worker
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
    STOP.update(asked=False, holds=0)
    signal.signal(signal.SIGTERM, ask_to_stop)
    first = a.worker == 1
    folders = Folders(state, a.stage)
    last = db.execute("SELECT value FROM meta WHERE key = 'discovered'").fetchone()
    if a.discover or first and (not last or time.time() - float(last[0]) > 3600 * float(batch.get("rediscover_hours", 24))):
        discover(db, remote, cfg["source"]["roots"])
        if a.discover:
            return 0
    if first:
        mirror.sync(folders)
    mode = batch.get("mode", "report")
    if a.stage == "magiv":
        col, attempts_col, note_col, todo = "magiv", "magiv_attempts", "magiv_note", ("pending",)
        extra, step = " AND status != 'flagged'", process_magiv
    else:
        col, attempts_col, note_col = "status", "attempts", "note"
        todo = ("pending", "reported") if mode == "write" else ("pending",)
        extra, step = " AND magiv = 'done'", process
    limit = a.limit if a.limit is not None else int(batch.get("limit") or 0)
    min_free = float(batch.get("min_free_memory_gib") or 0)
    min_gpu = float(batch.get("min_free_gpu_gib") or 0) if a.stage == "magiv" else 0
    max_ahead = int(batch.get("max_ahead") or 0) if a.stage == "magiv" else 0
    count = 0
    cfg["now_with"] = versions(cfg) if a.stage == "screenplay" and mode == "write" else {}
    if cfg["now_with"] and first:
        queue_stale(db, mirror, cfg, cfg["now_with"])
    again = a.stage == "screenplay" and cfg["tools"].get("series_cast") and cfg["tools"].get("second_pass")
    skip = set()  # folders that were busy the last time
    while not limit or count < limit:
        due = second_pass_due(db, todo, skip) if again else None
        if due:
            folder = os.path.dirname(due)
            if not folders.take(folder):
                skip.add(folder)
                continue
            try:
                # Another process may have done it, or queued a book again, just before.
                if second_pass_due(db, todo, skip) == due:
                    second_pass(db, mirror, cfg, due)
            except SystemExit as e:
                if e.code == EXIT_LOW_MEMORY:
                    log("stopping: low on memory, or the model server or the library host is unreachable; "
                        "the second pass stays queued")
                    return EXIT_LOW_MEMORY
                raise
            finally:
                folders.give(folder)
            continue
        if max_ahead:
            ahead = db.execute("SELECT count(*) FROM books WHERE status IN ('pending', 'reported') "
                               "AND magiv = 'done'").fetchone()[0]
            if ahead >= max_ahead:
                log(f"far enough ahead: {ahead} books wait for the screenplay stage (limit {max_ahead})")
                break
        rows = db.execute(f"SELECT path, {attempts_col}, stale FROM books WHERE {col} IN ({','.join('?' * len(todo))})"
                          f"{extra}", todo).fetchall()
        if not rows:
            log("queue empty")
            break
        row = next_book(rows, skip)
        if not row:  # all of them in folders that are busy
            time.sleep(LOCK_RETRY_S)
            skip.clear()
            continue
        if min_free and mem_available_gib() < min_free:
            log(f"stopping: less than {min_free} GiB of memory available; the queue is kept")
            return EXIT_LOW_MEMORY
        if min_gpu and gpu_free_gib() < min_gpu:
            log(f"stopping: less than {min_gpu} GiB of GPU memory free; the queue is kept")
            return EXIT_LOW_MEMORY
        path, folder = row[0], os.path.dirname(row[0])
        if not folders.take(folder):
            skip.add(folder)
            continue
        reservation = None
        try:
            try:
                with finish_first():  # so that a stop cannot come between reserving and remembering it
                    reservation = remote.acquire_book(path, a.stage)
            except SystemExit as e:
                if e.code == EXIT_LOW_MEMORY:
                    log("cannot reach reservation host; the queue is unchanged")
                    return EXIT_LOW_MEMORY
                raise
            except (OSError, RuntimeError, subprocess.SubprocessError) as e:
                log(f"cannot reserve book: {e}; the queue is unchanged")
                return EXIT_LOW_MEMORY
            if reservation is None:
                log(f"book reserved, its folder waits: {path}")
                skip.add(folder)
                continue
            current = db.execute(
                f"SELECT {attempts_col} FROM books WHERE path = ? AND {col} IN "
                f"({','.join('?' * len(todo))}){extra}", (path, *todo)).fetchone()
            if current is None:
                continue
            attempts = current[0]
            log(f"== [{a.stage}] {path}")
            t0 = time.time()
            try:
                status, note = step(db, remote, mirror, cfg, path)
            except SystemExit as e:
                if e.code == EXIT_LOW_MEMORY:
                    log("stopping: build-cbz-summary ran low on memory or lost the model server, or the library host is unreachable; the book stays queued")
                    return EXIT_LOW_MEMORY
                if isinstance(e, Stopping):
                    log("stopping as asked; the book stays queued")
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
                db.execute("UPDATE books SET status = 'flagged', note = ? WHERE path = ?", (note, path))
            db.commit()
            log(f"   {status} in {time.time() - t0:.0f}s: {note}")
            count += 1
            skip.clear()
        finally:
            try:
                if reservation:
                    remote.release_book(reservation)
            finally:
                folders.give(folder)
    return 0


if __name__ == "__main__":
    sys.exit(main())
