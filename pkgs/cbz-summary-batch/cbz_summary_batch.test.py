"""Test of cbz-summary-batch with fake ssh, build-cbz-summary and normalize-cbz-tags.

A temporary folder plays the remote library; the fake ssh runs each remote command there
with bash, and the fake tools act on the book's name: "flag" is flagged by the content check
(exit 3), "broken" fails in the screenplay stage and "magifail" in the magiv stage, "lowmem"
stops for memory (exit 75), "conflict" has its original changed while it is processed. The fake
build-cbz-summary writes sidecars beside the book as the real one does with --sidecars (and the
screenplay stage fails if the book's .magiv file is not there). Offline; needs bash, coreutils,
findutils and tar.

Run:
  python3 -I pkgs/cbz-summary-batch/cbz_summary_batch.test.py
"""
import glob
import io
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cbz_summary_batch as batch  # noqa: E402

FAKE_SSH = """#!BASH
# fake ssh: skip options and the target, run the command here
args=("$@"); i=0
while [ $i -lt ${#args[@]} ]; do
  case "${args[$i]}" in -F|-o|-i) i=$((i+2));; -*) i=$((i+1));; *) break;; esac
done
n=$(cat "$LIBRARY/drops" 2>/dev/null || echo 0)  # the next n connections fail
if [ "$n" -gt 0 ]; then
  echo $((n-1)) > "$LIBRARY/drops"; echo "connect to host library: No route to host" >&2; exit 255
fi
exec bash -c "${args[$((i+1))]}"
"""

FAKE_BUILD = """#!PYTHON
import json, os, shutil, sys, zipfile
a = sys.argv[1:]
book = a[a.index("-i") + 1]
name = os.path.basename(book)
stem, folder = os.path.splitext(name)[0], os.path.dirname(book)
side = {k: os.path.join(folder, d, stem + ext) for k, d, ext in
        (("magiv", ".magiv", ".json"), ("json", ".screenplay", ".json"), ("md", ".screenplay", ".md"))}
work = os.path.join(os.environ["XDG_CACHE_HOME"], "build-cbz-summary", stem + "-0123456789")  # <stem>-<book key>
if "--discard-work" in a:
    if os.path.isdir(work):
        shutil.rmtree(work)
    sys.exit(0)
with open(os.environ["ARGS_LOG"], "a") as f:
    f.write(json.dumps(a) + "\\n")
def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").write(text)
def mark(tag):
    with zipfile.ZipFile(book) as zi:
        items = [(i, zi.read(i)) for i in zi.infolist()]
    with zipfile.ZipFile(book, "w") as zo:
        for i, data in items:
            if i.filename == "ComicInfo.xml" and tag.encode() not in data:
                data = data.replace(b"</Tags>", b", " + tag.encode() + b"</Tags>")
            zo.writestr(i, data)
os.makedirs(work, exist_ok=True)
print(f"work folder: {work}", file=sys.stderr)
if "lowmem" in name:
    sys.exit(75)
assert "--sidecars" in a, a
if "--magi-only" in a:
    if "magifail" in name:
        print("detector crashed", file=sys.stderr)
        sys.exit(1)
    if not os.path.exists(side["magiv"]):
        put(side["magiv"], json.dumps({"book": name, "pages": []}))
    if "magiconflict" in name:
        with open(os.path.join(os.environ["LIBRARY"], "Manga", name), "ab") as f:
            f.write(b"edited elsewhere")
    if "--write-comicinfo" in a:
        mark("Magiv")
    sys.exit(0)
with open(os.environ["REUSE_LOG"], "a") as f:
    f.write(json.dumps([name, os.path.exists(side["json"])]) + "\\n")
if not os.path.exists(side["magiv"]):
    print("no .magiv file", file=sys.stderr)
    sys.exit(1)
if "noreview" in name:
    print("content check: FLAGGED (unclear): evidence is ambiguous pp. 3", file=sys.stderr)
    sys.exit(3)
if "broken" in name:
    print("    ^^^^^^^^", file=sys.stderr)
    print("model unreachable", file=sys.stderr)
    sys.exit(1)
if "conflict" in name:
    with open(os.path.join(os.environ["LIBRARY"], "Manga", name), "ab") as f:
        f.write(b"edited elsewhere")
with zipfile.ZipFile(book) as zi:
    items = [(i, zi.read(i)) for i in zi.infolist()]
with zipfile.ZipFile(book, "w") as zo:
    for i, data in items:
        if i.filename == "ComicInfo.xml":
            data = data.replace(b"</ComicInfo>", b"<Summary>Review summary</Summary><Characters>Ann</Characters></ComicInfo>")
            if os.path.exists(os.path.join(os.environ["LIBRARY"], "clean-recheck")):
                data = data.replace(b", Flagged", b"")
        zo.writestr(i, data)
put(side["json"], json.dumps({"source": name}))
put(side["md"], "# " + name)
if "--write-comicinfo" in a:
    mark("AI Summary")
    if "flag" in name and not os.path.exists(os.path.join(os.environ["LIBRARY"], "clean-recheck")):
        mark("Flagged")
js = a[a.index("--json") + 1]
json.dump({"source": name}, open(js, "w"))
if "flag" in name and not os.path.exists(os.path.join(os.environ["LIBRARY"], "clean-recheck")):
    print("content check: FLAGGED (unclear): evidence is ambiguous pp. 3", file=sys.stderr)
    sys.exit(3)
"""

FAKE_NORMALIZE = """#!PYTHON
import sys, zipfile
a = sys.argv[1:]
book = a[-1]
assert "--write" in a and "--report" in a and "--vocabulary" in a and "--rules" in a, a
with zipfile.ZipFile(book) as zi:
    items = [(i, zi.read(i)) for i in zi.infolist()]
with zipfile.ZipFile(book, "w") as zo:
    for i, data in items:
        zo.writestr(i, data.replace(b"<Tags>comedy", b"<Tags>Comedy") if i.filename == "ComicInfo.xml" else data)
"""


def make_book(path):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("001.png", b"page")
        z.writestr("ComicInfo.xml", "<ComicInfo><Title>t</Title><Tags>comedy</Tags></ComicInfo>")


def info(path):
    with zipfile.ZipFile(path) as z:
        return z.read("ComicInfo.xml").decode()


def main():
    tmp = tempfile.mkdtemp(prefix="cbz-summary-batch-test-")
    lib, state, bin_ = (os.path.join(tmp, d) for d in ("library", "state", "bin"))
    locks = os.path.join(lib, "locks")
    manga = os.path.join(lib, "Manga")
    os.makedirs(os.path.join(manga, "sub"))
    os.makedirs(locks)
    os.makedirs(bin_)
    for name, text in (("ssh", FAKE_SSH), ("build-cbz-summary", FAKE_BUILD), ("normalize-cbz-tags", FAKE_NORMALIZE)):
        p = os.path.join(bin_, name)
        with open(p, "w") as f:
            f.write(text.replace("PYTHON", sys.executable).replace("BASH", shutil.which("bash")))
        os.chmod(p, 0o755)
    os.environ.update(PATH=bin_ + os.pathsep + os.environ.get("PATH", ""), LIBRARY=lib,
                      ARGS_LOG=os.path.join(tmp, "args.jsonl"), REUSE_LOG=os.path.join(tmp, "reuse.jsonl"))
    names = ["a-ok.cbz", "b-flag.cbz", "c-broken.cbz", "d-conflict.cbz", "e-magifail.cbz", "z-lowmem.cbz"]
    for n in names:
        make_book(os.path.join(manga, n))
    make_book(os.path.join(manga, "sub", "k ok's (1).cbz"))  # spaces and quotes in the name
    make_book(os.path.join(manga, ".hidden.cbz"))
    open(os.path.join(manga, "notes.txt"), "w").close()
    os.chmod(os.path.join(manga, "a-ok.cbz"), 0o640)
    os.chmod(manga, 0o770)
    originals = {n: open(os.path.join(manga, n), "rb").read() for n in names}

    def config(mode, limit=0, min_free=0, sidecars="dry-run", min_gpu=0):
        path = os.path.join(tmp, f"{mode}.toml")
        with open(path, "w") as f:
            f.write(f'[source]\nssh = "batch@library"\nroots = ["{manga}"]\nlock_dir = "{locks}"\n'
                    f'[batch]\nstate_dir = "{state}"\nmode = "{mode}"\nlimit = {limit}\nmin_free_memory_gib = {min_free}\n'
                    f'sidecars = "{sidecars}"\nmin_free_gpu_gib = {min_gpu}\n'
                    f'[tools]\nbuild_cbz_summary = "build-cbz-summary"\nbuild_args = ["--write-comicinfo", "--content-check"]\n'
                    f'magiv_args = ["--device", "gpu"]\n'
                    f'normalize_cbz_tags = "normalize-cbz-tags"\nvocabulary = "v.json"\nrules = "r.json"\n')
        return path

    def statuses(col="status"):
        db = batch.open_db(state)
        att = "magiv_attempts" if col == "magiv" else "attempts"
        return {os.path.basename(p): (s, a) for p, s, a in db.execute(f"SELECT path, {col}, {att} FROM books")}

    def args_log():
        return [json.loads(line) for line in open(os.environ["ARGS_LOG"])]

    def dot_dirs(top):
        return sorted(os.path.relpath(os.path.join(d, x), top) for d, ds, _ in os.walk(top) for x in ds
                      if x.startswith("."))

    def mirrored(*parts):
        return os.path.join(state, "mirror", manga.lstrip("/"), *parts)

    # Magiv stage, sidecars in a dry run: the mirror gets every .magiv file, the library none,
    # and the dry-run list says what would be uploaded. It stops at the low-memory book.
    assert batch.main(["--config", config("report"), "--stage", "magiv"]) == batch.EXIT_LOW_MEMORY
    mg = statuses("magiv")
    assert set(mg) == {*names, "k ok's (1).cbz"}, mg  # no dot files, no other files
    assert mg["a-ok.cbz"] == ("done", 0) and mg["k ok's (1).cbz"] == ("done", 0), mg
    assert mg["e-magifail.cbz"] == ("failed", 3) and mg["z-lowmem.cbz"] == ("pending", 0), mg
    assert dot_dirs(lib) == [], dot_dirs(lib)
    assert os.path.isfile(mirrored(".magiv", "a-ok.json"))
    assert os.path.isfile(mirrored("sub", ".magiv", "k ok's (1).json"))
    dry = [json.loads(line) for line in open(os.path.join(state, "sidecars-dry-run.jsonl"))]
    assert ("put", os.path.join(manga, ".magiv", "a-ok.json")) in {(d["action"], d["file"]) for d in dry}, dry
    assert not any("magifail" in d["file"] for d in dry), dry
    assert all("--magi-only" in x and x[-2:] == ["--device", "gpu"] for x in args_log()), args_log()
    assert not [f for _, _, fs in os.walk(os.path.join(state, "mirror")) for f in fs if f.endswith(".cbz")]
    assert not os.path.exists(os.path.join(state, "cache", "build-cbz-summary", "a-ok-0123456789")), "magiv work folder kept"

    # Screenplay stage, report mode: only books with Magiv3 done; nothing is written back.
    os.remove(os.environ["ARGS_LOG"])
    assert batch.main(["--config", config("report")]) == 0
    st = statuses()
    assert st["a-ok.cbz"] == ("reported", 0) and st["k ok's (1).cbz"] == ("reported", 0), st
    assert st["b-flag.cbz"] == ("flagged", 0) and st["c-broken.cbz"] == ("failed", 3), st
    assert st["d-conflict.cbz"] == ("reported", 0), st  # nothing to copy back in report mode
    assert st["e-magifail.cbz"] == ("pending", 0) and st["z-lowmem.cbz"] == ("pending", 0), st
    assert statuses("magiv")["b-flag.cbz"][0] == "done"
    note = batch.open_db(state).execute("SELECT note FROM books WHERE path LIKE '%c-broken.cbz'").fetchone()[0]
    assert note.startswith("build-cbz-summary exit 1: model unreachable\n"), note
    for n in names:
        if n != "d-conflict.cbz":
            assert open(os.path.join(manga, n), "rb").read() == originals[n], n
    assert dot_dirs(lib) == [], dot_dirs(lib)
    report = [json.loads(line) for line in open(os.path.join(state, "report.jsonl"))]
    ok = next(r for r in report if r["path"].endswith("a-ok.cbz") and r.get("stage") != "magiv")
    assert ok["written"] is False and ok["changes"]["Tags"] == ["comedy", "Comedy, AI Summary"], ok
    assert ok["changes"]["Characters"] == ["", "Ann"], ok
    assert ok["sidecars_uploaded"] is False and "put .screenplay/a-ok.json" in ok["sidecars"], ok
    flagged_report = next(r for r in report if r["path"].endswith("b-flag.cbz") and r.get("status") == "flagged")
    assert flagged_report["written"] is False and flagged_report["changes"]["Tags"] == ["comedy", "Comedy, AI Summary, Flagged"]
    assert flagged_report["changes"]["Summary"] == ["", "Review summary"]
    assert os.path.isfile(mirrored(".screenplay", "a-ok.md"))
    # A flagged book retains its review summary and sidecars in report mode.
    jsons = os.listdir(os.path.join(state, "json"))
    assert any("flag" in j for j in jsons) and any("a-ok" in j for j in jsons), jsons
    assert os.path.isdir(os.path.join(state, "cache", "build-cbz-summary", "b-flag-0123456789"))
    assert os.path.isdir(os.path.join(state, "cache", "build-cbz-summary", "a-ok-0123456789"))
    assert os.path.exists(mirrored(".magiv", "b-flag.json"))
    assert os.path.exists(mirrored(".screenplay", "b-flag.md"))
    assert os.listdir(os.path.join(state, "books")) == [], os.listdir(os.path.join(state, "books"))
    assert all("--write-comicinfo" in x and "--content-check" in x and "--magi-only" not in x for x in args_log())

    out = io.StringIO()
    sys.stdout, saved = out, sys.stdout
    batch.main(["--config", config("report"), "--status"])
    sys.stdout = saved
    assert "flagged" in out.getvalue() and "content check: FLAGGED (unclear)" in out.getvalue(), out.getvalue()
    assert "detector crashed" in out.getvalue() and "not yet uploaded" in out.getvalue(), out.getvalue()
    # Every flag is also kept in flagged.jsonl, apart from the queue.
    flags = [json.loads(line) for line in open(os.path.join(state, "flagged.jsonl"))]
    assert [f["path"].rsplit("/", 1)[1] for f in flags] == ["b-flag.cbz"], flags
    assert flags[0]["reason"].startswith("content check: FLAGGED (unclear)") and flags[0]["date"], flags
    assert "flagged.jsonl (1)" in out.getvalue(), out.getvalue()

    # Too little memory, or GPU memory for the magiv stage: no book is started.
    n = len(args_log())
    assert batch.main(["--config", config("report", min_free=10 ** 9), "--stage", "magiv"]) == batch.EXIT_LOW_MEMORY
    real_gpu, batch.gpu_free_gib = batch.gpu_free_gib, lambda: 1.0
    assert batch.main(["--config", config("report", min_gpu=2), "--stage", "magiv"]) == batch.EXIT_LOW_MEMORY
    assert batch.main(["--config", config("report", min_gpu=2)]) == 0  # the other stage ignores it
    batch.gpu_free_gib = real_gpu
    assert len(args_log()) == n
    assert batch.gpu_free_gib(os.path.join(tmp, "no-drm")) == float("inf")

    # --no-upload with sidecars = "write": a run uploads nothing, not even what earlier runs left
    # unsynced (a run used to sync those first); they wait for a later run or --sync.
    waiting = batch.open_db(state).execute("SELECT count(*) FROM books WHERE unsynced = 1").fetchone()[0]
    assert waiting > 0
    assert batch.main(["--config", config("report", sidecars="write"), "--no-upload"]) == 0
    assert dot_dirs(lib) == [], dot_dirs(lib)
    assert batch.open_db(state).execute("SELECT count(*) FROM books WHERE unsynced = 1").fetchone()[0] == waiting
    try:
        batch.main(["--config", config("report", sidecars="write"), "--sync", "--no-upload"])
        raise SystemExit("--sync --no-upload should be refused")
    except SystemExit as e:
        assert e.code == 2, e

    # --sync with sidecars = "write": the dry run's files go up; a new folder takes the book
    # folder's mode, a file the book's.
    assert batch.main(["--config", config("report", sidecars="write"), "--sync"]) == 0
    assert dot_dirs(lib) == ["Manga/.magiv", "Manga/.screenplay", "Manga/sub/.magiv", "Manga/sub/.screenplay"], dot_dirs(lib)
    assert stat.S_IMODE(os.stat(os.path.join(manga, ".magiv")).st_mode) == 0o770
    assert stat.S_IMODE(os.stat(os.path.join(manga, ".magiv", "a-ok.json")).st_mode) == 0o640
    assert open(os.path.join(manga, ".screenplay", "a-ok.md")).read() == "# a-ok.cbz"
    assert sorted(os.listdir(os.path.join(manga, ".magiv"))) == ["a-ok.json", "b-flag.json", "c-broken.json", "d-conflict.json"]
    assert not [f for _, _, fs in os.walk(lib) for f in fs if f.endswith(".cbz-summary-batch")]
    assert batch.open_db(state).execute("SELECT count(*) FROM books WHERE unsynced = 1").fetchone()[0] == 0

    # Write mode, the mirror lost: the library's .magiv files come back for the screenplay stage
    # (the fake fails without one). Reported books are done again and written back, keeping their
    # mode; a book changed on the source meanwhile is left alone and retried; --limit stops early.
    shutil.rmtree(os.path.join(state, "mirror"))
    os.rename(os.path.join(manga, "z-lowmem.cbz"), os.path.join(manga, "y-later.cbz"))
    make_book(os.path.join(manga, "m-flag.cbz"))
    make_book(os.path.join(manga, "n-magiconflict.cbz"))
    make_book(os.path.join(manga, "o-flagconflict.cbz"))
    make_book(os.path.join(manga, "p-flagcopyconflict.cbz"))
    make_book(os.path.join(manga, "q-noreview.cbz"))
    cfg = config("write", sidecars="write")
    assert batch.main(["--config", cfg, "--limit", "1"]) == 0
    assert statuses()["a-ok.cbz"][0] == "done" and statuses()["d-conflict.cbz"][0] == "reported"
    target = os.path.join(manga, "a-ok.cbz")
    assert "<Characters>Ann</Characters>" in info(target) and "<Tags>Comedy, AI Summary</Tags>" in info(target)
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o640
    assert not [f for f in os.listdir(manga) if f.endswith(".cbz-summary-batch")]
    assert batch.main(["--config", cfg, "--discover"]) == 0
    assert batch.main(["--config", cfg, "--stage", "magiv"]) == 0
    mg = statuses("magiv")
    assert mg["z-lowmem.cbz"] == ("missing", 0) and statuses()["z-lowmem.cbz"][0] == "missing", mg
    # Still gone: a scan leaves it missing. Back in the library: the next scan queues it for both
    # stages, and touches no other book.
    assert batch.main(["--config", cfg, "--discover"]) == 0
    assert statuses()["z-lowmem.cbz"][0] == "missing"
    others = {k: v for k, v in statuses().items() if k != "z-lowmem.cbz"}
    make_book(os.path.join(manga, "z-lowmem.cbz"))
    assert batch.main(["--config", cfg, "--discover"]) == 0
    assert statuses()["z-lowmem.cbz"] == ("pending", 0) and statuses("magiv")["z-lowmem.cbz"] == ("pending", 0)
    assert {k: v for k, v in statuses().items() if k != "z-lowmem.cbz"} == others
    os.remove(os.path.join(manga, "z-lowmem.cbz"))
    assert batch.main(["--config", cfg, "--stage", "magiv"]) == 0
    assert mg["m-flag.cbz"] == ("done", 0) and mg["y-later.cbz"] == ("done", 0), mg
    assert mg["n-magiconflict.cbz"] == ("failed", 3)
    assert "Magiv" not in info(os.path.join(manga, "n-magiconflict.cbz"))
    assert not os.path.exists(os.path.join(manga, ".magiv", "n-magiconflict.json"))
    assert os.path.isfile(os.path.join(manga, ".magiv", "m-flag.json"))  # uploaded at once
    assert "Magiv" in info(os.path.join(manga, "m-flag.cbz"))
    assert batch.main(["--config", cfg]) == 0
    st = statuses()
    assert st["d-conflict.cbz"] == ("failed", 3), st
    conflicted = open(os.path.join(manga, "d-conflict.cbz"), "rb").read()
    assert conflicted.endswith(b"edited elsewhere") and b"Ann" not in conflicted
    assert st["k ok's (1).cbz"][0] == "done" and "Ann" in info(os.path.join(manga, "sub", "k ok's (1).cbz"))
    assert st["y-later.cbz"][0] == "done" and os.path.isfile(os.path.join(manga, ".screenplay", "y-later.json"))
    # The flagged book retains its original, review summary, tag and sidecars.
    assert st["m-flag.cbz"][0] == "flagged" and os.path.exists(os.path.join(manga, ".magiv", "m-flag.json"))
    assert "<Tags>Comedy, Magiv, AI Summary, Flagged</Tags>" in info(os.path.join(manga, "m-flag.cbz"))
    assert "<Summary>Review summary</Summary>" in info(os.path.join(manga, "m-flag.cbz"))
    assert os.path.exists(os.path.join(manga, ".screenplay", "m-flag.md"))
    assert st["o-flagconflict.cbz"] == ("failed", 3)
    assert "Flagged" not in info(os.path.join(manga, "o-flagconflict.cbz"))
    assert os.path.exists(os.path.join(manga, ".magiv", "o-flagconflict.json"))
    assert st["p-flagcopyconflict.cbz"] == ("failed", 3)
    assert "Flagged" not in info(os.path.join(manga, "p-flagcopyconflict.cbz"))
    assert os.path.exists(os.path.join(manga, ".magiv", "p-flagcopyconflict.json"))
    assert st["q-noreview.cbz"] == ("failed", 3)
    assert "Flagged" not in info(os.path.join(manga, "q-noreview.cbz"))

    # Flagged and finished books can be requeued without deleting library sidecars.
    flag, later = os.path.join(manga, "m-flag.cbz"), os.path.join(manga, "y-later.cbz")
    mirror_later = os.path.join(state, "mirror", manga.lstrip("/"))
    assert os.path.isfile(os.path.join(mirror_later, ".screenplay", "y-later.json"))
    assert glob.glob(os.path.join(state, "cache", "build-cbz-summary", "y-later-*"))
    other_work = os.path.join(state, "cache", "build-cbz-summary", "y-later-aaaaaaaaaa")
    os.makedirs(other_work)
    db = batch.open_db(state)
    db.execute("UPDATE books SET unsynced = 1 WHERE path = ?", (later,))
    db.commit()
    assert batch.main(["--config", cfg, "--requeue", flag + "x"]) == 2
    assert batch.main(["--config", cfg, "--requeue", flag, later]) == 0
    db = batch.open_db(state)
    row = lambda p: db.execute("SELECT status, attempts, magiv, note FROM books WHERE path = ?", (p,)).fetchone()
    assert row(flag)[:3] == ("pending", 0, "done"), row(flag)
    assert row(later)[:3] == ("pending", 0, "done"), row(later)
    assert not os.path.exists(os.path.join(mirror_later, ".screenplay", "y-later.json"))
    assert os.path.isfile(os.path.join(mirror_later, ".magiv", "y-later.json"))
    assert os.path.isdir(other_work)
    assert batch.main(["--config", cfg, "--sync"]) == 0
    assert os.path.isfile(os.path.join(manga, ".screenplay", "y-later.json"))
    assert any("m-flag" in line for line in open(os.path.join(state, "flagged.jsonl")))  # the record stays
    assert batch.main(["--config", cfg, "--stage", "magiv"]) == 0 and batch.main(["--config", cfg]) == 0
    reused = [json.loads(line) for line in open(os.environ["REUSE_LOG"])]
    assert [present for name, present in reused if name == "y-later.cbz"][-1] is False, reused
    assert os.path.isdir(other_work)
    st = statuses()
    assert st["m-flag.cbz"][0] == "flagged" and st["y-later.cbz"][0] == "done", st
    assert info(flag).count("Flagged") == 1
    assert sum("m-flag" in line for line in open(os.path.join(state, "flagged.jsonl"))) == 2
    open(os.path.join(lib, "clean-recheck"), "w").close()
    assert batch.main(["--config", cfg, "--requeue", flag]) == 0
    assert batch.main(["--config", cfg]) == 0
    assert statuses()["m-flag.cbz"][0] == "done" and "Flagged" not in info(flag)
    assert "<Summary>Review summary</Summary>" in info(flag)
    os.remove(os.path.join(lib, "clean-recheck"))
    report_conflict = os.path.join(manga, "s-flagconflict.cbz")
    make_book(report_conflict)
    report_cfg = config("report")
    assert batch.main(["--config", report_cfg, "--discover"]) == 0
    assert batch.main(["--config", report_cfg, "--stage", "magiv"]) == 0
    assert batch.main(["--config", report_cfg]) == 0
    assert statuses()["s-flagconflict.cbz"] == ("failed", 3)
    assert "Flagged" not in info(report_conflict)
    assert batch.open_db(state).execute("SELECT redo FROM books WHERE path = ?", (report_conflict,)).fetchone()[0] == 1

    # The library moved: the queue follows.
    total = batch.open_db(state).execute("SELECT count(*) FROM books").fetchone()[0]
    assert batch.main(["--config", cfg, "--move-root", manga, lib + "/Moved"]) == 0
    db = batch.open_db(state)
    assert db.execute("SELECT count(*) FROM books WHERE path LIKE ?", (lib + "/Moved/%",)).fetchone()[0] == total
    assert db.execute("SELECT path FROM books WHERE path LIKE '%k ok%'").fetchone()[0] == lib + "/Moved/sub/k ok's (1).cbz"
    shutil.rmtree(tmp)


def test_library_host_unreachable():
    """A lost connection is not a missing book: the batch waits for the host, then goes on, and
    if the host stays away it stops with the book still queued and no attempt used."""
    tmp = tempfile.mkdtemp(prefix="cbz-summary-batch-test-")
    lib, bin_ = os.path.join(tmp, "library"), os.path.join(tmp, "bin")
    os.makedirs(lib)
    os.makedirs(bin_)
    ssh = os.path.join(bin_, "ssh")
    with open(ssh, "w") as f:
        f.write(FAKE_SSH.replace("BASH", shutil.which("bash")))
    os.chmod(ssh, 0o755)
    book, here = os.path.join(lib, "a.cbz"), os.path.join(tmp, "here.cbz")
    make_book(book)
    old_env = dict(os.environ)
    os.environ.update(PATH=bin_ + os.pathsep + os.environ.get("PATH", ""), LIBRARY=lib)

    def drop(n):
        with open(os.path.join(lib, "drops"), "w") as f:
            f.write(str(n))

    batch.OFFLINE_RETRY_S = 0
    remote = batch.Remote({"ssh": "batch@library"}, tmp)
    drop(2)
    was = remote.stat(book)
    assert was is not None and was[0] == os.path.getsize(book), was
    assert remote.stat(os.path.join(lib, "gone.cbz")) is None
    drop(1)
    remote.fetch(book, here)
    assert open(here, "rb").read() == open(book, "rb").read()
    with open(here, "ab") as f:
        f.write(b"changed")
    drop(1)
    assert remote.replace(book, here, *was) is True
    assert open(book, "rb").read() == open(here, "rb").read()

    # The host stays away: both stages stop as for low memory, the book untouched in the queue.
    state = os.path.join(tmp, "state")
    os.makedirs(state)
    db = batch.open_db(state)
    db.execute("INSERT INTO books (path, magiv) VALUES (?, 'pending')", (book,))
    db.execute("INSERT INTO books (path, magiv) VALUES (?, 'done')", (book + "2",))
    db.execute("INSERT INTO meta VALUES ('discovered', ?)", (str(batch.time.time()),))
    db.commit()
    config = os.path.join(tmp, "c.toml")
    with open(config, "w") as f:
        f.write(f'[source]\nssh = "batch@library"\nroots = ["{lib}"]\n[batch]\nstate_dir = "{state}"\n')
    before = db.execute("SELECT path, status, attempts, magiv, magiv_attempts FROM books ORDER BY path").fetchall()
    batch.OFFLINE_MAX_S = 0
    drop(10 ** 6)
    codes = [batch.main(["--config", config, "--stage", s]) for s in batch.STAGES]
    after = db.execute("SELECT path, status, attempts, magiv, magiv_attempts FROM books ORDER BY path").fetchall()
    assert after == before, after
    assert codes == [batch.EXIT_LOW_MEMORY] * 2, codes
    os.environ.clear()
    os.environ.update(old_env)
    shutil.rmtree(tmp)


def test_json_path():
    """A long library path still makes a valid file name, one per book; a short one is unchanged."""
    long = "/lib/" + "- Some Author - " + "A Very Long Title " * 8 + "/" + "A Very Long Title " * 8 + "{}.cbz"
    a, b = batch.json_path("/s", long.format(1)), batch.json_path("/s", long.format(2))
    assert a != b and all(len(os.path.basename(x).encode()) <= 255 for x in (a, b)), (a, b)
    assert batch.json_path("/s", "/lib/x/y (1).cbz") == "/s/json/lib_x_y_1_.cbz.json"


def test_old_queue_upgrades():
    """A queue from before the stages gains the magiv columns; flagged books are skipped there."""
    tmp = tempfile.mkdtemp(prefix="cbz-summary-batch-test-")
    db = sqlite3.connect(os.path.join(tmp, "state.db"))
    db.executescript(batch.SCHEMA)
    db.executemany("INSERT INTO books (path, status) VALUES (?, ?)",
                   [("/l/a.cbz", "flagged"), ("/l/b.cbz", "reported"), ("/l/c.cbz", "pending")])
    db.commit()
    db.close()
    got = dict(batch.open_db(tmp).execute("SELECT path, magiv FROM books"))
    assert got == {"/l/a.cbz": "skipped", "/l/b.cbz": "pending", "/l/c.cbz": "pending"}, got
    batch.open_db(tmp)  # again: nothing to add
    shutil.rmtree(tmp)


def test_nested_series_cast_upload():
    """A crop path two levels under .series-cast must be created, not fail on mkdir."""
    tmp = tempfile.mkdtemp(prefix="cbz-summary-batch-put-")
    try:
        book = os.path.join(tmp, "ch.cbz")
        open(book, "wb").write(b"book")
        remote = batch.Remote({"ssh": "batch@library"}, tmp)
        remote.run = lambda script, input=None, check=False, **k: __import__("subprocess").run(
            ["bash", "-c", script], input=input, capture_output=True)
        remote.put(book, ".series-cast/crops/Author/S1-1.jpg", b"jpeg-bytes")
        dest = os.path.join(tmp, ".series-cast", "crops", "Author", "S1-1.jpg")
        assert open(dest, "rb").read() == b"jpeg-bytes", dest
        remote.put(book, ".series-cast/crops/Example Author/S1-1.jpg", b"spaced")
        spaced = os.path.join(tmp, ".series-cast", "crops", "Example Author", "S1-1.jpg")
        assert open(spaced, "rb").read() == b"spaced", spaced
    finally:
        shutil.rmtree(tmp)


def test_linking_files_travel():
    """The folder's finished screenplays come from the library once; the ones linking rewrote
    go back with the next book, and the list of them does not."""
    tmp = tempfile.mkdtemp(prefix="cbz-summary-batch-link-")
    try:
        lib = os.path.join(tmp, "lib", "Tea's Vol 1")
        os.makedirs(os.path.join(lib, ".screenplay"))
        for n in ("Tea 01.json", "Tea 01.md", "Tea 02.json", ".hidden.json"):
            open(os.path.join(lib, ".screenplay", n), "w").write("old")
        book = os.path.join(lib, "Tea 02.cbz")
        open(book, "w").write("book")
        db = batch.open_db(tmp)
        remote = batch.Remote({"ssh": "batch@library"}, tmp)
        remote.run = lambda script, input=None, check=False, **k: __import__("subprocess").run(
            ["bash", "-c", script], input=input, capture_output=True)
        mirror = batch.Mirror(db, remote, {"batch": {"state_dir": tmp, "sidecars": "write"}})
        mirror.pull_siblings(book)
        folder = os.path.dirname(mirror.book(book))
        assert sorted(os.listdir(os.path.join(folder, ".screenplay"))) == ["Tea 01.json", "Tea 01.md"]
        assert remote.sibling_screenplays(book, {".screenplay/" + n for n in os.listdir(
            os.path.join(folder, ".screenplay"))} | set(batch.sidecar_names(book))) == {}
        open(os.path.join(folder, ".screenplay", "Tea 01.json"), "w").write("linked")
        os.makedirs(os.path.join(folder, ".series-cast"))
        open(os.path.join(folder, ".series-cast", "Tea.json"), "w").write("{}")
        note = os.path.join(folder, ".series-cast", "pending-uploads.txt")
        open(note, "w").write(".screenplay/Tea 01.json\n")
        mirror.push(book)
        assert open(os.path.join(lib, ".screenplay", "Tea 01.json")).read() == "linked"
        assert os.listdir(os.path.join(lib, ".series-cast")) == ["Tea.json"] and not os.path.exists(note)
    finally:
        shutil.rmtree(tmp)


def test_second_pass_when_folder_is_read():
    """It waits for the folder's last book, runs once, uploads what it rewrote, and gives up after
    three failures. A book that cannot be read does not hold it back."""
    tmp = tempfile.mkdtemp(prefix="cbz-summary-batch-pass-")
    try:
        lib = os.path.join(tmp, "lib", "Tea_Shop")
        os.makedirs(os.path.join(lib, ".screenplay"))
        open(os.path.join(lib, "c01.cbz"), "w").close()
        db = batch.open_db(tmp)
        key = "second_pass:" + lib
        for n, status, magiv in ((1, "done", "done"), (2, "pending", "pending"), (3, "pending", "failed")):
            db.execute("INSERT INTO books (path, status, magiv) VALUES (?, ?, ?)", (f"{lib}/c0{n}.cbz", status, magiv))
        # Another folder's queue, below this one, does not count.
        db.execute("INSERT INTO books (path) VALUES (?)", (f"{lib}/sub/c01.cbz",))
        db.execute("INSERT INTO meta VALUES (?, '0')", (key,))
        assert batch.second_pass_due(db, ("pending",)) is None
        db.execute("UPDATE books SET status = 'flagged' WHERE path = ?", (f"{lib}/c02.cbz",))
        due = batch.second_pass_due(db, ("pending",))
        assert due == f"{lib}/c01.cbz", due
        remote = batch.Remote({"ssh": "batch@library"}, tmp)
        remote.run = lambda script, input=None, check=False, **k: __import__("subprocess").run(
            ["bash", "-c", script], input=input, capture_output=True)
        mirror = batch.Mirror(db, remote, {"batch": {"state_dir": tmp, "sidecars": "write"}})
        tool = os.path.join(tmp, "tool")
        with open(tool, "w") as f:
            f.write(f"#!{shutil.which('bash')}\n" + '[ "$1" = --series-cast-second-pass ] && [ "$3" = --share ] || exit 9\n'
                    'cd "$2" || exit 8\n[ ! -e fail ] || exit 1\n[ ! -e low ] || exit 75\n'
                    'mkdir -p .screenplay .series-cast\necho named > .screenplay/c02.json\n'
                    'echo .screenplay/c02.json > .series-cast/pending-uploads.txt\n')
        os.chmod(tool, 0o755)
        cfg = {"batch": {"state_dir": tmp}, "tools": {"build_cbz_summary": tool, "second_pass_args": ["--share"]}}
        folder = os.path.dirname(mirror.book(due))
        os.makedirs(folder)
        open(os.path.join(folder, "low"), "w").close()
        try:
            batch.second_pass(db, mirror, cfg, due)
            raise AssertionError("low memory did not stop it")
        except SystemExit as e:
            assert e.code == 75 and batch.second_pass_due(db, ("pending",)) == due
        os.remove(os.path.join(folder, "low"))
        assert batch.second_pass(db, mirror, cfg, due)
        assert open(os.path.join(lib, ".screenplay", "c02.json")).read() == "named\n"
        # A finished book that got other names there has its summary written again, twice at most.
        renamed, plain = f"{lib}/c07.cbz", f"{lib}/c08.cbz"
        for p, made in ((renamed, {"pages": "p"}), (plain, {"pages": "p", "summary": "s"})):
            db.execute("INSERT INTO books (path, status, magiv) VALUES (?, 'done', 'done')", (p,))
            with open(os.path.join(folder, ".screenplay", os.path.basename(p)[:-3] + "json"), "w") as f:
                json.dump({"made_with": made}, f)

        def queued(names):
            db.execute("INSERT OR REPLACE INTO meta VALUES (?, '0')", (key,))
            assert batch.second_pass(db, mirror, dict(cfg, now_with=dict({"names": names}, **more)), due)
            got = db.execute("SELECT path, stale FROM books WHERE status = 'pending' AND stale IS NOT NULL").fetchall()
            db.execute("UPDATE books SET status = 'done', stale = NULL WHERE path = ?", (renamed,))
            return got
        more = {}
        assert queued("n1") == []  # summaries are not refreshed here
        more = {"summary": "s"}
        assert [queued(n) for n in ("n1", "n1", "n1", "n2")] == [[(renamed, "summary")]] * 2 + [[], [(renamed, "summary")]]
        db.execute("DELETE FROM books WHERE path IN (?, ?)", (renamed, plain))
        db.execute("DELETE FROM meta WHERE key LIKE 'names:%' OR key LIKE 'second_pass:%'")
        assert batch.second_pass_due(db, ("pending",)) is None
        db.execute("INSERT INTO meta VALUES (?, '0')", (key,))
        batch.move_root(db, os.path.join(tmp, "lib"), os.path.join(tmp, "new"))
        assert batch.second_pass_due(db, ("pending",)) == due.replace("/lib/", "/new/")
        batch.move_root(db, os.path.join(tmp, "new"), os.path.join(tmp, "lib"))
        open(os.path.join(folder, "fail"), "w").close()
        assert [batch.second_pass_due(db, ("pending",)) == due and batch.second_pass(db, mirror, cfg, due)
                for _ in range(3)] == [False] * 3
        assert batch.second_pass_due(db, ("pending",)) is None
        assert db.execute("SELECT status FROM books WHERE path = ?", (due,)).fetchone()[0] == "done"
        # The queue loop runs it after the folder's last book, and only with both settings on.
        locks = os.path.join(tmp, "locks")
        os.mkdir(locks)
        for on, want in (("true", ["c01.cbz", "c02.cbz", "pass"]), ("false", ["c01.cbz", "c02.cbz"])):
            state = os.path.join(tmp, "loop-" + on)
            os.makedirs(state)
            loop = batch.open_db(state)
            for n in (1, 2):
                loop.execute("INSERT INTO books (path, magiv) VALUES (?, 'done')", (f"{lib}/c0{n}.cbz",))
            loop.execute("INSERT INTO meta VALUES ('discovered', ?)", (str(__import__("time").time()),))
            loop.execute("INSERT INTO meta VALUES (?, '0')", (key,))
            loop.commit()
            conf = os.path.join(state, "c.toml")
            with open(conf, "w") as f:
                f.write(f'[source]\nssh = "batch@library"\nroots = []\nlock_dir = "{locks}"\n[batch]\nstate_dir = "{state}"\n'
                        f'mode = "write"\n[tools]\nseries_cast = true\nsecond_pass = {on}\n')
            ran, real = [], (batch.process, batch.run_tool)
            batch.process = lambda db, remote, mirror, cfg, path: (ran.append(os.path.basename(path)), ("done", ""))[1]
            batch.run_tool = lambda cmd, env: (ran.append("pass"), __import__("subprocess").CompletedProcess(cmd, 0, "", ""))[1]
            push, batch.Mirror.push = batch.Mirror.push, lambda self, path, theirs=None: []
            remote_run = batch.Remote.run
            batch.Remote.run = lambda self, script, stdin=None, stdout=None, check=True, input=None: __import__(
                "subprocess").run(["bash", "-c", script], input=input, stdin=stdin, check=check,
                                  stdout=stdout or -1, stderr=-1)
            try:
                assert batch.main(["--config", conf]) == 0 and ran == want, (on, ran)
            finally:
                batch.process, batch.run_tool = real
                batch.Mirror.push = push
                batch.Remote.run = remote_run
    finally:
        shutil.rmtree(tmp)


def test_out_of_date_books_come_back():
    """Only what was made with something else is queued again, the quick ones first; nothing the
    second time. Flagged, failed and missing books, and folders never asked for names, stay."""
    tmp = tempfile.mkdtemp(prefix="cbz-summary-batch-stale-")
    try:
        lib, state = os.path.join(tmp, "lib", "Tea"), os.path.join(tmp, "state")
        locks = os.path.join(tmp, "locks")
        os.makedirs(lib)
        os.makedirs(state)
        os.makedirs(locks)
        now = {"magiv": "m1", "pages": "p1", "summary": "s1", "check": "c1", "tags": "t1", "names": "n1"}
        versions, tool = os.path.join(tmp, "versions.json"), os.path.join(tmp, "tool")
        with open(tool, "w") as f:
            f.write(f"""#!{sys.executable}
import json, os, sys
a, now = sys.argv[1:], json.load(open({versions!r}))
if "--versions" in a:
    assert "--content-check" in a
    print(json.dumps(now)); sys.exit()
if "--series-cast-second-pass" in a:
    open({tmp!r} + "/log", "a").write("names\\n"); sys.exit()
book = a[a.index("-i") + 1]
assert "--refresh" in a and a[a.index("--record-input") + 1] == "rules-from=abc"
name = os.path.splitext(os.path.basename(book))[0]
open({tmp!r} + "/log", "a").write(name + "\\n")
side = os.path.join(os.path.dirname(book), ".screenplay")
os.makedirs(side, exist_ok=True)
json.dump({{"made_with": dict(now, inputs={{}})}}, open(os.path.join(side, name + ".json"), "w"))
""")
        os.chmod(tool, 0o755)
        rules, vocab, conf = (os.path.join(tmp, n) for n in ("rules.json", "vocab.json", "c.toml"))
        for p in (rules, vocab):
            open(p, "w").write("{}")

        def config(refresh='["magiv", "pages", "summary", "check", "tags", "names", "rules"]'):
            with open(conf, "w") as f:
                f.write(f'[source]\nssh = "batch@library"\nroots = []\nlock_dir = "{locks}"\n[batch]\nstate_dir = "{state}"\nmode = "write"\n'
                        f'sidecars = "write"\n[tools]\nbuild_cbz_summary = "{tool}"\nbuild_args = ["--content-check"]\n'
                        f'normalize_cbz_tags = "true"\nrules = "{rules}"\nvocabulary = "{vocab}"\nseries_cast = true\n'
                        f'second_pass = true\nrefresh = {refresh}\n[tools.inputs]\nrules-from = "abc"\n')

        def run(**changed):
            now.update(changed)
            with open(versions, "w") as f:
                json.dump(now, f)
            open(os.path.join(tmp, "log"), "w").close()
            real = batch.Remote.run
            batch.Remote.run = lambda self, script, stdin=None, stdout=None, check=True, input=None: __import__(
                "subprocess").run(["bash", "-c", script], input=input, stdin=stdin, check=check,
                                  stdout=stdout or -1, stderr=-1)
            try:
                assert batch.main(["--config", conf]) == 0
            finally:
                batch.Remote.run = real
            return open(os.path.join(tmp, "log")).read().split()

        db = batch.open_db(state)
        db.execute("INSERT INTO meta VALUES ('discovered', ?)", (str(__import__("time").time()),))
        for name, status, magiv in (("c01", "done", "done"), ("c02", "done", "done"), ("c03", "pending", "done"),
                                    ("c04", "failed", "done"), ("c05", "flagged", "skipped"), ("c06", "missing", "missing"),
                                    ("c07", "flagged", "done")):
            if name != "c06":
                make_book(os.path.join(lib, name + ".cbz"))
            db.execute("INSERT INTO books (path, status, magiv) VALUES (?, ?, ?)", (f"{lib}/{name}.cbz", status, magiv))
        # c01 was made before versions were kept. c02 only has an older question, so it is quick.
        rules_now = __import__("hashlib").sha256(b"{}{}").hexdigest()[:12]
        db.execute("UPDATE books SET made = ? WHERE path = ?", (json.dumps(dict(now, check="c0", rules=rules_now)), f"{lib}/c02.cbz"))
        db.commit()
        config()
        assert run() == ["c02", "c01", "c03", "names"]
        assert run() == []
        assert dict(db.execute("SELECT substr(path, -7, 3), status FROM books")) == {
            "c01": "done", "c02": "done", "c03": "done", "c04": "failed", "c05": "flagged", "c06": "missing", "c07": "flagged"}
        assert run(check="c2") == ["c01", "c02", "c03", "names"] and run() == []
        assert run(names="n2") == ["names"] and run() == []
        with open(rules, "w") as f:
            f.write('{"x": 1}')
        assert run()[:3] == ["c01", "c02", "c03"] and run() == []
        # Newer detection also sends the book through the Magiv3 stage again.
        db.execute("DELETE FROM meta WHERE key LIKE '%:%'")
        db.commit()
        assert run(magiv="m2", pages="p2") == []
        assert db.execute("SELECT count(*) FROM books WHERE magiv = 'pending' AND stale = 'magiv,pages'").fetchone()[0] == 3
        # A part that is not listed is not looked at.
        db.execute("UPDATE books SET status = 'done', magiv = 'done', stale = NULL WHERE status = 'pending'")
        db.commit()
        config('["check"]')
        assert run(tags="t9") == []
    finally:
        shutil.rmtree(tmp)


def test_chapter_order():
    """c02 is read before c10, and a series stays in one folder before another."""
    rows = [("/lib/B/c01.cbz", 0), ("/lib/A/c10.cbz", 0), ("/lib/A/c02.cbz", 0)]
    assert batch.next_book(rows)[0] == "/lib/A/c02.cbz"
    # Quick rechecks first, then books to read again, then new ones.
    rows = [("/lib/A/c01.cbz", 0, None), ("/lib/B/c01.cbz", 0, "pages,check"), ("/lib/C/c01.cbz", 0, "check,rules")]
    assert [r[0][5] for r in (batch.next_book(rows), batch.next_book(rows[:2]), batch.next_book(rows[:1]))] == ["C", "B", "A"]
    rows = [("/lib/A/c02.cbz", 0)]
    assert [batch.next_book(rows)[0]] and batch.chapter_sort_key("/lib/A/c02.cbz") < batch.chapter_sort_key("/lib/A/c10.cbz")


def test_book_reservations():
    """Local cleanup and remote workers contend on the same durable reservation."""
    import book_lock
    import subprocess
    with tempfile.TemporaryDirectory(prefix="cbz-lock-test-") as tmp:
        library, bin_dir, locks = (os.path.join(tmp, n) for n in ("library", "bin", "locks"))
        for folder in (library, bin_dir, locks):
            os.mkdir(folder)
        fake_ssh = os.path.join(bin_dir, "ssh")
        with open(fake_ssh, "w") as f:
            f.write(FAKE_SSH.replace("BASH", shutil.which("bash")))
        os.chmod(fake_ssh, 0o755)
        saved = dict(os.environ)
        os.environ.update(PATH=bin_dir + os.pathsep + os.environ["PATH"], LIBRARY=library)
        try:
            remote = batch.Remote({"ssh": "batch@library", "lock_dir": locks}, tmp)
            path = os.path.join(library, "Example Author's book.cbz")
            first = remote.acquire_book(path, "magiv")
            assert first is not None, os.listdir(locks)
            assert os.stat(first.directory).st_mode & 0o777 == 0o770
            assert os.stat(os.path.join(first.directory, "owner")).st_mode & 0o777 == 0o660
            assert book_lock.acquired(remote.run(book_lock.acquire_script(first), check=False))
            assert book_lock.acquire_local(locks, path, "cleanup") is None
            assert remote.acquire_book(path, "screenplay") is None
            try:
                remote.release_book(book_lock.Reservation(first.directory, "{}"))
                raise AssertionError("a different owner released the reservation")
            except RuntimeError as e:
                assert "owner mismatch" in str(e)
            assert book_lock.acquire_local(locks, path, "cleanup") is None
            marker = os.path.join(tmp, "ran")
            command = [sys.executable, os.path.join(os.path.dirname(batch.__file__), "book_lock.py"),
                       "--lock-dir", locks, "--book", path, "--", sys.executable, "-c",
                       f"open({marker!r}, 'w').close()"]
            assert subprocess.run(command, capture_output=True).returncode == 75
            assert not os.path.exists(marker)
            second = book_lock.acquire_local(locks, path + "2", "cleanup")
            assert second is not None
            book_lock.release_local(second)
            remote.release_book(first)
            cleanup = book_lock.acquire_local(locks, path, "cleanup")
            assert cleanup is not None and remote.acquire_book(path, "magiv") is None
            book_lock.release_local(cleanup)
            last = remote.acquire_book(path, "screenplay")
            assert last is not None
            remote.release_book(last)
            assert subprocess.run(command, capture_output=True).returncode == 0
            assert os.path.exists(marker)
            failed = command[:-1] + ["raise SystemExit(75)"]
            error = subprocess.run(failed, capture_output=True)
            assert error.returncode == 1 and b"not a reservation conflict" in error.stderr
            assert not os.path.exists(first.directory)
            crashed = path + "3"
            child = ("import sys; sys.path.insert(0, " + repr(os.path.dirname(batch.__file__)) + "); "
                     "import book_lock; assert book_lock.acquire_local(" + repr(locks) + ", " + repr(crashed)
                     + ", 'cleanup')")
            subprocess.run([sys.executable, "-I", "-c", child], check=True)
            assert remote.acquire_book(crashed, "magiv") is None
        finally:
            os.environ.clear()
            os.environ.update(saved)


def test_stage_reservations():
    """Busy work is not attempted; a flag reaches the queue before its reservation is released."""
    import book_lock
    with tempfile.TemporaryDirectory(prefix="cbz-lock-stage-") as tmp:
        library, bin_dir, locks, state = (os.path.join(tmp, n) for n in ("library", "bin", "locks", "state"))
        for folder in (library, bin_dir, locks, state):
            os.mkdir(folder)
        fake_ssh = os.path.join(bin_dir, "ssh")
        with open(fake_ssh, "w") as f:
            f.write(FAKE_SSH.replace("BASH", shutil.which("bash")))
        os.chmod(fake_ssh, 0o755)
        path, config = os.path.join(library, "Example.cbz"), os.path.join(tmp, "config.toml")
        make_book(path)
        db = batch.open_db(state)
        db.execute("INSERT INTO books (path, magiv) VALUES (?, 'done')", (path,))
        db.execute("INSERT INTO meta VALUES ('discovered', ?)", (str(batch.time.time()),))
        db.commit()
        with open(config, "w") as f:
            f.write(f'[source]\nssh = "batch@library"\nroots = []\nlock_dir = "{locks}"\n'
                    f'[batch]\nstate_dir = "{state}"\nmode = "write"\n')
        saved = dict(os.environ)
        os.environ.update(PATH=bin_dir + os.pathsep + os.environ["PATH"], LIBRARY=library)
        original_sleep, original_process, original_release = batch.time.sleep, batch.process, batch.Remote.release_book

        class StopWaiting(Exception):
            pass

        def stop_waiting(_):
            raise StopWaiting()

        try:
            held = book_lock.acquire_local(locks, path, "cleanup")
            assert held is not None
            batch.time.sleep = stop_waiting
            try:
                batch.main(["--config", config])
                raise AssertionError("a busy book was not skipped")
            except StopWaiting:
                pass
            assert db.execute("SELECT status, attempts FROM books WHERE path = ?", (path,)).fetchone() == ("pending", 0)
            book_lock.release_local(held)
            batch.time.sleep = original_sleep
            batch.process = lambda *args: ("flagged", "review")

            def check_release(remote, lock):
                assert db.execute("SELECT status FROM books WHERE path = ?", (path,)).fetchone() == ("flagged",)
                assert book_lock.acquire_local(locks, path, "cleanup") is None
                original_release(remote, lock)

            batch.Remote.release_book = check_release
            assert batch.main(["--config", config]) == 0
            db.execute("UPDATE books SET magiv = 'pending' WHERE path = ?", (path,))
            db.commit()
            assert batch.main(["--config", config, "--stage", "magiv"]) == 0
            assert db.execute("SELECT magiv, magiv_attempts FROM books WHERE path = ?", (path,)).fetchone() == ("pending", 0)
        finally:
            batch.time.sleep, batch.process, batch.Remote.release_book = original_sleep, original_process, original_release
            db.close()
            os.environ.clear()
            os.environ.update(saved)


def test_processes_side_by_side():
    """Two processes share the queue without working in one folder at once; a stop releases the book; a
    reservation left behind holds up only its own folder; the magiv stage ends far enough ahead."""
    import book_lock
    import signal
    import subprocess
    import time
    with tempfile.TemporaryDirectory(prefix="cbz-side-") as tmp:
        library, bin_dir, locks = (os.path.join(tmp, n) for n in ("library", "bin", "locks"))
        for folder in (library, bin_dir, locks):
            os.mkdir(folder)
        ran, slow = os.path.join(tmp, "ran"), os.path.join(tmp, "slow")
        tool = os.path.join(tmp, "tool")
        for path, text in ((os.path.join(bin_dir, "ssh"), FAKE_SSH.replace("BASH", shutil.which("bash"))),
                           (tool, f"""#!{sys.executable}
import json, os, sys, time
book = sys.argv[sys.argv.index("-i") + 1]
def note(what):
    fd = os.open({ran!r}, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    os.write(fd, (json.dumps([what, os.path.relpath(book, sys.argv[0] + "/..").split("/library/")[1], time.monotonic(),
                              sys.argv[sys.argv.index("-o") + 1] if "-o" in sys.argv else ""]) + "\\n").encode())
note("start")
time.sleep(30 if os.path.exists({slow!r}) else 0.4)
note("end")
""")):
            with open(path, "w") as f:
                f.write(text)
            os.chmod(path, 0o755)
        env = dict(os.environ, PATH=bin_dir + os.pathsep + os.environ["PATH"], LIBRARY=library)

        def setup(name, books, magiv="done", extra=""):
            state = os.path.join(tmp, name)
            os.mkdir(state)
            db = batch.open_db(state)
            for book in books:
                path = os.path.join(library, book)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                make_book(path)
                db.execute("INSERT INTO books (path, magiv) VALUES (?, ?)", (path, magiv))
            db.execute("INSERT INTO meta VALUES ('discovered', ?)", (str(time.time()),))
            db.commit()
            config = os.path.join(state, "config.toml")
            with open(config, "w") as f:
                f.write(f'[source]\nssh = "batch@library"\nroots = []\nlock_dir = "{locks}"\n[batch]\n'
                        f'state_dir = "{state}"\nmode = "write"\n{extra}\n[tools]\nbuild_cbz_summary = "{tool}"\n'
                        'normalize_cbz_tags = ""\n')
            if os.path.exists(ran):
                os.remove(ran)
            return db, config

        def start(config, *args):
            return subprocess.Popen([sys.executable, "-B", "-I", batch.__file__, "--config", config, *args], env=env,
                                    stderr=subprocess.PIPE, text=True)

        def log():
            if not os.path.exists(ran):
                return []
            with open(ran) as f:
                return [json.loads(line) for line in f if line.endswith("\n")]

        def wait(done, what):
            end = time.monotonic() + 20
            while not done():
                assert time.monotonic() < end, what
                time.sleep(0.05)

        books = [f"{folder}/c0{n}.cbz" for folder in ("Tea Shop", "Rice Shop") for n in (1, 2, 3)]
        db, config = setup("two", books)
        both = [start(config), start(config, "--worker", "2")]
        errors = [p.communicate(timeout=60)[1] for p in both]
        assert [p.returncode for p in both] == [0, 0], errors
        assert db.execute("SELECT status, count(*) FROM books GROUP BY 1").fetchall() == [("done", 6)], errors
        spans = {}
        for what, book, at, out in log():
            spans.setdefault(book, {})[what] = at
            spans[book]["out"] = out
        assert sorted(spans) == sorted(books) and len(log()) == 12, log()  # each book once
        for folder in ("Tea Shop", "Rice Shop"):  # one after the other, in order
            a, b, c = (spans[f"{folder}/c0{n}.cbz"] for n in (1, 2, 3))
            assert a["end"] < b["start"] and b["end"] < c["start"], spans
        x, y = spans["Tea Shop/c01.cbz"], spans["Rice Shop/c01.cbz"]
        assert x["start"] < y["end"] and y["start"] < x["end"], spans  # side by side
        assert x["out"] != y["out"], spans
        assert os.listdir(locks) == []

        # The folder lock by itself: another process cannot take the folder until this one gives it back.
        mine = batch.Folders(tmp, "screenplay")
        other = [sys.executable, "-B", "-I", "-c", f"import sys; sys.path.insert(0, {os.path.dirname(batch.__file__)!r}); "
                 f"import cbz_summary_batch as b; f = b.Folders({tmp!r}, 'screenplay'); print(f.take('/a'), f.take('/b'))"]
        assert mine.take("/a")
        assert subprocess.run(other, capture_output=True, text=True).stdout == "False True\n"
        mine.give("/a")  # and the other process's lock on /b ended with it
        assert mine.take("/b") and subprocess.run(other, capture_output=True, text=True).stdout == "True False\n"
        mine.file.close()

        # Stopped halfway: the book is released and stays queued, without using an attempt.
        db, config = setup("stop", ["Tea Shop/c01.cbz"])
        open(slow, "w").close()
        p = start(config)
        wait(log, "the tool did not start")
        assert len(os.listdir(locks)) == 1
        t0 = time.monotonic()
        p.send_signal(signal.SIGTERM)
        error = p.communicate(timeout=20)[1]
        assert p.returncode == 0 and time.monotonic() - t0 < 10 and "stopping as asked" in error, (p.returncode, error)
        assert os.listdir(locks) == [] and [r[0] for r in log()] == ["start"]
        assert db.execute("SELECT status, attempts FROM books").fetchall() == [("pending", 0)]
        os.remove(slow)

        # A reservation nobody releases: its folder waits, the others are read.
        db, config = setup("held", ["A Shop/c01.cbz", "A Shop/c02.cbz", "Tea Shop/c01.cbz"])
        held = book_lock.acquire_local(locks, os.path.join(library, "A Shop/c01.cbz"), "screenplay")
        p = start(config)
        wait(lambda: db.execute("SELECT count(*) FROM books WHERE status = 'done'").fetchone()[0], "it waited for one book")
        assert {r[1] for r in log()} == {"Tea Shop/c01.cbz"}, log()
        p.send_signal(signal.SIGTERM)
        assert p.wait(timeout=20) == 0
        p.stderr.close()
        book_lock.release_local(held)

        # Two books wait for the other stage already.
        db, config = setup("ahead", ["Tea Shop/c01.cbz", "Tea Shop/c02.cbz"], extra="max_ahead = 2")
        db.execute("INSERT INTO books (path) VALUES (?)", (os.path.join(library, "Tea Shop/c03.cbz"),))
        db.commit()
        p = start(config, "--stage", "magiv")
        assert "far enough ahead" in p.communicate(timeout=20)[1] and p.returncode == 0 and log() == []
        db.execute("UPDATE books SET status = 'done' WHERE path LIKE '%c01.cbz'")
        db.commit()
        p = start(config, "--stage", "magiv", "--limit", "1")
        p.communicate(timeout=20)
        assert [r[1] for r in log()] == ["Tea Shop/c03.cbz"] * 2, log()


test_book_reservations()
test_stage_reservations()
test_processes_side_by_side()
test_nested_series_cast_upload()
test_chapter_order()
test_linking_files_travel()
test_second_pass_when_folder_is_read()
test_out_of_date_books_come_back()
test_library_host_unreachable()
test_json_path()
test_old_queue_upgrades()
main()
print("ok")
