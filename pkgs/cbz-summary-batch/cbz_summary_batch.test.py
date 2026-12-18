"""Test of cbz-summary-batch with fake ssh, build-cbz-summary and normalize-cbz-tags.

A temporary folder plays the remote library; the fake ssh runs each remote command there
with bash, and the fake tools act on the book's name: "flag" is flagged by the content check
(exit 3), "broken" fails, "lowmem" stops for memory (exit 75), "conflict" has its original
changed while it is processed. Offline; needs bash, coreutils and findutils.

Run:
  python3 -I pkgs/cbz-summary-batch/cbz_summary_batch.test.py
"""
import io
import json
import os
import shutil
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
exec bash -c "${args[$((i+1))]}"
"""

FAKE_BUILD = """#!PYTHON
import json, os, sys, zipfile
a = sys.argv[1:]
book, js = a[a.index("-i") + 1], a[a.index("--json") + 1]
name = os.path.basename(book)
work = os.path.join(os.environ["XDG_CACHE_HOME"], "build-cbz-summary", name)
os.makedirs(work, exist_ok=True)
print(f"work folder: {work}", file=sys.stderr)
with open(os.environ["ARGS_LOG"], "a") as f:
    f.write(json.dumps(a) + "\\n")
if "flag" in name:
    print("content check: FLAGGED (unclear): an age is not given pp. 3", file=sys.stderr)
    sys.exit(3)
if "broken" in name:
    print("    ^^^^^^^^", file=sys.stderr)
    print("model unreachable", file=sys.stderr)
    sys.exit(1)
if "lowmem" in name:
    sys.exit(75)
if "conflict" in name:
    with open(os.path.join(os.environ["LIBRARY"], "Manga", name), "ab") as f:
        f.write(b"edited elsewhere")
with zipfile.ZipFile(book) as zi:
    items = [(i, zi.read(i)) for i in zi.infolist()]
with zipfile.ZipFile(book, "w") as zo:
    for i, data in items:
        if i.filename == "ComicInfo.xml":
            data = data.replace(b"</ComicInfo>", b"<Characters>Ann</Characters></ComicInfo>")
        zo.writestr(i, data)
json.dump({"source": name}, open(js, "w"))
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
        zo.writestr(i, data.replace(b"<Tags>busty</Tags>", b"<Tags>Busty</Tags>") if i.filename == "ComicInfo.xml" else data)
"""


def make_book(path):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("001.png", b"page")
        z.writestr("ComicInfo.xml", "<ComicInfo><Title>t</Title><Tags>busty</Tags></ComicInfo>")


def info(path):
    with zipfile.ZipFile(path) as z:
        return z.read("ComicInfo.xml").decode()


def main():
    tmp = tempfile.mkdtemp(prefix="cbz-summary-batch-test-")
    lib, state, bin_ = (os.path.join(tmp, d) for d in ("library", "state", "bin"))
    os.makedirs(os.path.join(lib, "Manga", "sub"))
    os.makedirs(bin_)
    for name, text in (("ssh", FAKE_SSH), ("build-cbz-summary", FAKE_BUILD), ("normalize-cbz-tags", FAKE_NORMALIZE)):
        p = os.path.join(bin_, name)
        with open(p, "w") as f:
            f.write(text.replace("PYTHON", sys.executable).replace("BASH", shutil.which("bash")))
        os.chmod(p, 0o755)
    os.environ.update(PATH=bin_ + os.pathsep + os.environ.get("PATH", ""), LIBRARY=lib,
                      ARGS_LOG=os.path.join(tmp, "args.jsonl"))
    names = ["a-ok.cbz", "b-flag.cbz", "c-broken.cbz", "d-conflict.cbz", "z-lowmem.cbz"]
    for n in names:
        make_book(os.path.join(lib, "Manga", n))
    make_book(os.path.join(lib, "Manga", "sub", "k ok's (1).cbz"))  # spaces and quotes in the name
    make_book(os.path.join(lib, "Manga", ".hidden.cbz"))
    open(os.path.join(lib, "Manga", "notes.txt"), "w").close()
    os.chmod(os.path.join(lib, "Manga", "a-ok.cbz"), 0o640)
    originals = {n: open(os.path.join(lib, "Manga", n), "rb").read() for n in names}

    def config(mode, limit=0, min_free=0):
        path = os.path.join(tmp, f"{mode}.toml")
        with open(path, "w") as f:
            f.write(f'[source]\nssh = "batch@library"\nroots = ["{lib}/Manga"]\n'
                    f'[batch]\nstate_dir = "{state}"\nmode = "{mode}"\nlimit = {limit}\nmin_free_memory_gib = {min_free}\n'
                    f'[tools]\nbuild_cbz_summary = "build-cbz-summary"\nbuild_args = ["--write-comicinfo", "--content-check"]\n'
                    f'normalize_cbz_tags = "normalize-cbz-tags"\nvocabulary = "v.json"\nrules = "r.json"\n')
        return path

    def statuses():
        db = batch.open_db(state)
        return {os.path.basename(p): (s, a) for p, s, a in db.execute("SELECT path, status, attempts FROM books")}

    # Report mode: everything is read, nothing is written back; it stops at the low-memory book.
    assert batch.main(["--config", config("report")]) == batch.EXIT_LOW_MEMORY
    st = statuses()
    assert set(st) == {*names, "k ok's (1).cbz"}, st  # no dot files, no other files
    assert st["a-ok.cbz"] == ("reported", 0) and st["k ok's (1).cbz"] == ("reported", 0), st
    assert st["b-flag.cbz"] == ("flagged", 0) and st["c-broken.cbz"] == ("failed", 3), st
    assert st["d-conflict.cbz"] == ("reported", 0), st  # nothing to copy back in report mode
    note = batch.open_db(state).execute("SELECT note FROM books WHERE path LIKE '%c-broken.cbz'").fetchone()[0]
    assert note.startswith("build-cbz-summary exit 1: model unreachable\n"), note
    assert st["z-lowmem.cbz"] == ("pending", 0), st
    for n in names:
        if n != "d-conflict.cbz":
            assert open(os.path.join(lib, "Manga", n), "rb").read() == originals[n], n
    report = [json.loads(line) for line in open(os.path.join(state, "report.jsonl"))]
    ok = next(r for r in report if r["path"].endswith("a-ok.cbz"))
    assert ok["written"] is False and ok["changes"]["Tags"] == ["busty", "Busty"], ok
    assert ok["changes"]["Characters"] == ["", "Ann"], ok
    # A flagged book leaves nothing behind: no JSON, no work folder; only its path and the reason.
    jsons = os.listdir(os.path.join(state, "json"))
    assert not any("flag" in j for j in jsons) and any("a-ok" in j for j in jsons), jsons
    assert not os.path.exists(os.path.join(state, "cache", "build-cbz-summary", "b-flag.cbz"))
    assert os.path.isdir(os.path.join(state, "cache", "build-cbz-summary", "a-ok.cbz"))
    assert os.listdir(os.path.join(state, "books")) == [], os.listdir(os.path.join(state, "books"))
    args = [json.loads(line) for line in open(os.environ["ARGS_LOG"])]
    assert all("--write-comicinfo" in x and "--content-check" in x for x in args), args

    out = io.StringIO()
    sys.stdout, saved = out, sys.stdout
    batch.main(["--config", config("report"), "--status"])
    sys.stdout = saved
    assert "flagged" in out.getvalue() and "content check: FLAGGED (unclear)" in out.getvalue(), out.getvalue()

    # Too little memory: no book is started.
    n = len(open(os.environ["ARGS_LOG"]).readlines())
    assert batch.main(["--config", config("report", min_free=10 ** 9)]) == batch.EXIT_LOW_MEMORY
    assert len(open(os.environ["ARGS_LOG"]).readlines()) == n

    # Write mode: reported books are done again and written back, keeping their mode; a book
    # changed on the source meanwhile is left alone and retried; --limit stops early.
    os.rename(os.path.join(lib, "Manga", "z-lowmem.cbz"), os.path.join(lib, "Manga", "y-later.cbz"))
    assert batch.main(["--config", config("write"), "--limit", "1"]) == 0
    assert statuses()["a-ok.cbz"][0] == "done" and statuses()["d-conflict.cbz"][0] == "reported"
    target = os.path.join(lib, "Manga", "a-ok.cbz")
    assert "<Characters>Ann</Characters>" in info(target) and "<Tags>Busty</Tags>" in info(target)
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o640
    assert not [f for f in os.listdir(os.path.join(lib, "Manga")) if f.endswith(".cbz-summary-batch")]
    assert batch.main(["--config", config("write")]) == 0
    st = statuses()
    assert st["d-conflict.cbz"] == ("failed", 3), st
    conflicted = open(os.path.join(lib, "Manga", "d-conflict.cbz"), "rb").read()
    assert conflicted.endswith(b"edited elsewhere") and b"Ann" not in conflicted
    assert st["k ok's (1).cbz"][0] == "done" and "Ann" in info(os.path.join(lib, "Manga", "sub", "k ok's (1).cbz"))
    assert st["z-lowmem.cbz"] == ("missing", 0), st  # gone from the source
    batch.main(["--config", config("write"), "--discover"])
    assert statuses()["y-later.cbz"] == ("pending", 0)
    shutil.rmtree(tmp)
    print("ok")


main()
