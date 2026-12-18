"""End-to-end test of the build-cbz-summary CLI against a fake vision-model server.

Builds a three-page CBZ and a Magiv3 output for it in a temporary folder, serves
canned answers from a local HTTP server (no real model, no network), and checks
the screenplay, cast, summary and JSON outputs, a resumed run, --summary-only,
ComicInfo.xml writing and tags from a vocabulary.
The Magiv3 detector itself is not run (it needs torch and the model): the test
passes its output with --magi, and covers --no-magi.

Run (offline, needs only Python 3 and Pillow):
  nix shell --impure --expr "(import <nixpkgs> {}).python3.withPackages (p: [ p.pillow ])" -c python3 -I pkgs/build-cbz-summary/build_cbz_summary.test.py
"""
import http.server
import io
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import zipfile

from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_cbz_summary  # noqa: E402

CALLS = []
HEALTH_GETS = []
CHECK = {"minor": "no", "reason": "adults only"}


def page_answer(labels):
    out = []
    for lab in labels:
        out += [f"=PAGE {lab} story", "PEOPLE A=C1 B=C2", "PANEL a kitchen | C1 C2",
                "C1 hands C2 a cup of tea. C2 smiles and takes it with both hands.",
                "T1 C1 speech: Here you go, Bob!", "T2 C2 speech: Thanks, Ann.", "T3 SFX: clink",
                "NAME addressed BOB who=C2 by=C1 | Here you go, Bob!",
                "NAME addressed ANN who=C1 by=C2 | Thanks, Ann."]
    out += ["=CAST C1 | long red hair, tall | host", "=CAST C2 | short black hair | guest",
            "=STORY C1 serves C2 tea."]
    return "\n".join(out)


class Fake(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        CALLS.append(body)
        c = body["messages"][-1]["content"]
        if isinstance(c, list):
            labels = re.search(r"labels in order: ([^.]*)\.", c[0]["text"]).group(1).split(", ")
            text = page_answer(labels)
        elif "Check it for one thing only" in c:
            text = json.dumps(CHECK)
        elif c.startswith("You tag a manga"):
            text = json.dumps({
                "present": [{"tag": "Green Tea", "confidence": "certain", "pages": "001", "evidence": "matcha"},
                            {"tag": "Cooking", "confidence": "likely", "pages": "002", "evidence": "a pot"}],
                "contradicted": [{"tag": "No Cooking", "pages": "002", "evidence": "Ann cooks dinner"}]})
        elif "Which of these pairs are the SAME person" in c:
            text = json.dumps({"merges": []})
        elif c.startswith("Screenplay ("):
            text = json.dumps({"scenes": [{"pages": "1-3", "setting": "a kitchen",
                                           "summary": "Ann serves Bob tea, three times."}]})
        else:
            text = json.dumps({"synopsis": "Ann and Bob share tea.", "chapters": [],
                               "themes": ["hospitality"], "keywords": ["tea"]})
        r = json.dumps({"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(r)

    def do_GET(self):
        HEALTH_GETS.append(self.path)
        r = json.dumps({"all_models_loaded": [{"model_name": "fake-vision", "type": "llm"},
                                              {"model_name": "other", "type": "llm"}],
                        "max_models": {"llm": 2}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(r)

    def log_message(self, *a):
        pass


def magi_record(label):
    return {"page": label, "detections": {
        "panels": [[0, 0, 200, 300]], "characters": [[10, 10, 90, 200], [110, 10, 190, 200]],
        "texts": [[20, 210, 90, 240], [120, 210, 190, 240], [80, 250, 120, 270]],
        "character_cluster_labels": [0, 1], "text_character_associations": [[0, 0], [1, 1]],
        "is_essential_text": [True, True, False]},
        "ocr": {"ocr_texts": ["Here you go, Bob!", "Thanks, Ann.", "clink"],
                "bboxes": [[20, 210, 90, 240], [120, 210, 190, 240], [80, 250, 120, 270]]}}


def rezip(src, dst, comicinfo):
    with zipfile.ZipFile(src) as zi, zipfile.ZipFile(dst, "w") as zo:
        for info in zi.infolist():
            if info.filename != "ComicInfo.xml":
                zo.writestr(info, zi.read(info))
        zo.writestr("ComicInfo.xml", comicinfo)


def main():
    tmp = tempfile.mkdtemp(prefix="build-cbz-summary-test-")
    os.environ.update({"XDG_CONFIG_HOME": os.path.join(tmp, "config"), "XDG_CACHE_HOME": os.path.join(tmp, "cache"),
                       "BUILD_CBZ_SUMMARY_SYSTEM_CONFIG": os.path.join(tmp, "none.toml"),
                       "LEMONADE_API_KEY": "test-key"})
    srv = http.server.HTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    cfg = os.path.join(tmp, "test.toml")
    with open(cfg, "w") as f:
        f.write(f'[llm]\nurl = "http://127.0.0.1:{srv.server_port}/v1"\nmodel = "fake-vision"\n'
                '[magi]\nsound_effects = "Bonk, Fwoosh"\n')

    book = os.path.join(tmp, "Tea Time 01.cbz")
    with zipfile.ZipFile(book, "w") as z:
        for k in (1, 2, 3):
            buf = io.BytesIO()
            Image.new("RGB", (200, 300), (255, 255, 255)).save(buf, "PNG")
            z.writestr(f"pages/{k:03d}.png", buf.getvalue())
    magi = os.path.join(tmp, "magi.json")
    with open(magi, "w") as f:
        json.dump([magi_record(f"{k:03d}") for k in (1, 2, 3)], f)

    out = os.path.join(tmp, "out")
    build_cbz_summary.main(["-i", book, "--config", cfg, "--magi", magi, "--cast", f"{out}/cast.md",
                            "--summary", f"{out}/summary.md", "--json", f"{out}/book.json"])

    md = open(os.path.join(tmp, "Tea Time 01.md")).read()  # -o defaults to the book's name
    assert "### Page 001" in md and "### Page 003" in md, md[:500]
    assert "> **BOB**: Thanks, Ann." in md and "> **ANN**: Here you go, Bob!" in md, md
    assert "SFX: clink" in md and "## Story summary" in md and "Ann and Bob share tea." in md, md
    cast = open(f"{out}/cast.md").read()
    assert "**ANN** (3 lines)" in cast and "**BOB** (3 lines)" in cast and "long red hair" in cast, cast
    summary = open(f"{out}/summary.md").read()
    assert summary.startswith("# Tea Time 01.cbz") and "Ann serves Bob tea" in summary, summary
    assert "---" not in summary.splitlines()[:3], summary
    doc = json.load(open(f"{out}/book.json"))
    assert len(doc["pages"]) == 3 and doc["cast"]["C2"]["name"] == "BOB" and doc["index"]["keywords"] == ["tea"]

    page_calls = [c for c in CALLS if isinstance(c["messages"][-1]["content"], list)]
    assert len(page_calls) == 2, len(page_calls)  # two pages per call
    assert all(c["model"] == "fake-vision" for c in CALLS)
    first = page_calls[0]["messages"][-1]["content"][0]["text"]
    assert "PEOPLE <letter>=<ID>" in first and "red boxes with letters are people" in first
    assert "words\n  like Bonk, Fwoosh go in" in first, first  # [magi] sound_effects
    assert '"Here you go, Bob!"' in page_calls[0]["messages"][-1]["content"][1]["text"]  # Magi OCR hint

    # The work folder is kept: a second run reads no pages again, and --summary-only redoes only the summary.
    work = build_cbz_summary.default_work(book)
    assert os.path.exists(os.path.join(work, "pages.raw.jsonl")), os.listdir(tmp)
    n = len(CALLS)
    build_cbz_summary.main(["-i", book, "--config", cfg, "--magi", magi, "-o", f"{out}/again.md"])
    assert not any(isinstance(c["messages"][-1]["content"], list) for c in CALLS[n:]), "resumed run re-read pages"
    n = len(CALLS)
    build_cbz_summary.main(["-i", book, "--config", cfg, "--summary-only", "-o", f"{out}/resummary.md"])
    assert len(CALLS) - n == 2 and "Ann and Bob share tea." in open(f"{out}/resummary.md").read()

    # ComicInfo.xml from the finished run, without the model: a dry run first, then for real.
    n = len(CALLS)
    before = open(book, "rb").read()
    build_cbz_summary.main(["-i", book, "--config", cfg, "--comicinfo-only", "--dry-run"])
    assert open(book, "rb").read() == before and len(CALLS) == n
    build_cbz_summary.main(["-i", book, "--config", cfg, "--comicinfo-only"])
    with zipfile.ZipFile(book) as z:
        ci = z.read("ComicInfo.xml").decode()
    assert "<Characters>Ann, Bob</Characters>" in ci and "Ann and Bob share tea." in ci, ci
    assert "build-cbz-summary: v" in ci and "model=fake-vision" in ci, ci
    assert len(CALLS) == n and build_cbz_summary.default_work(book) == work

    # Tags from a vocabulary. The book has a misspelled tag, one the vocabulary removes, one it
    # doesn't know, a Genre, and "No Cooking", which the (fake) model says page 002 contradicts.
    vocab = os.path.join(tmp, "vocab.json")
    with open(vocab, "w") as f:
        json.dump({"version": 7, "remove": ["Misc"], "tags": {
            "Tea": {"description": "tea is drunk or served"},
            "Green Tea": {"description": "the tea is green tea", "implies": ["Tea"]},
            "Cooking": {"description": "someone cooks"},
            "No Cooking": {"description": "no cooking anywhere; eating may still appear", "removable": True},
            "Glasses": {"description": "wears glasses", "aliases": ["Spectacles"]},
            "Comedy": {"description": "played for laughs", "field": "Genre"}}}, f)
    with open(cfg, "a") as f:
        f.write(f'[tags]\nvocabulary = "{vocab}"\nprompt_rules = ["Count tea only when it is drunk."]\n')
    with zipfile.ZipFile(book) as z:
        xml = z.read("ComicInfo.xml").decode()
    xml = xml.replace("<Notes>", "<Tags>Spectacles, No Cooking, Misc, Mystery</Tags><Genre>comedy</Genre><Notes>")
    staged = book + ".new"
    rezip(book, staged, xml)
    os.replace(staged, book)
    assert build_cbz_summary.default_work(book) == work
    assert [x[0] for x in build_cbz_summary.page_sizes(book)] == ["001", "002", "003"]

    def info():
        with zipfile.ZipFile(book) as z:
            return z.read("ComicInfo.xml").decode()

    n, before = len(CALLS), open(book, "rb").read()
    build_cbz_summary.main(["-i", book, "--config", cfg, "--tags-only"])  # shows only
    tag_calls = [c for c in CALLS[n:] if c["messages"][-1]["content"].startswith("You tag a manga")]
    assert len(CALLS) - n == 1 and len(tag_calls) == 1, CALLS[n:]
    assert "The book already has these tags: Glasses, No Cooking, Comedy" in tag_calls[0]["messages"][-1]["content"]
    assert "\n- Count tea only when it is drunk.\n- \"contradicted\"" in tag_calls[0]["messages"][-1]["content"]
    assert open(book, "rb").read() == before and os.path.exists(os.path.join(work, "tags.json"))
    build_cbz_summary.main(["-i", book, "--config", cfg, "--tags-only", "--remove-tags", "--dry-run"])
    assert open(book, "rb").read() == before and len(CALLS) - n == 1  # answer reused
    build_cbz_summary.main(["-i", book, "--config", cfg, "--tags-only", "--remove-tags"])
    ci = info()
    assert "<Tags>Glasses, Mystery, Green Tea, Tea</Tags>" in ci and "<Genre>Comedy</Genre>" in ci, ci
    assert "| tags vocab 7: added Green Tea, Tea; removed No Cooking, Misc" in ci, ci
    assert "Ann and Bob share tea." in ci and len(CALLS) - n == 1, ci  # summary untouched, no new call
    after = open(book, "rb").read()
    build_cbz_summary.main(["-i", book, "--config", cfg, "--tags-only", "--remove-tags"])
    assert open(book, "rb").read() == after and len(CALLS) - n == 1  # nothing left to do
    # Rewriting the summary keeps the tag record in Notes.
    build_cbz_summary.main(["-i", book, "--config", cfg, "--comicinfo-only"])
    assert "| tags vocab 7: added Green Tea, Tea; removed No Cooking, Misc" in info(), info()
    # The content check refuses to run, rather than pass, without [check] prompt in the config.
    before, n = open(book, "rb").read(), len(CALLS)
    try:
        build_cbz_summary.main(["-i", book, "--config", cfg, "--comicinfo-only", "--content-check"])
        raise AssertionError("the content check ran without a prompt")
    except SystemExit as e:
        assert "[check] prompt" in str(e.code), e.code
    assert open(book, "rb").read() == before and len(CALLS) == n
    with open(cfg, "a") as f:
        f.write('[check]\nprompt = "Check it for one thing only: whether anyone is under 18."\n')
    # The content check: a flagged book gets nothing written (exit 3); the answer is kept and
    # reused for the same summary. With --share free-slot every request first asks /health.
    CHECK.update(minor="unclear", reason="a character's age is not given")
    before, n = open(book, "rb").read(), len(CALLS)
    try:
        build_cbz_summary.main(["-i", book, "--config", cfg, "--comicinfo-only", "--content-check",
                                "--share", "free-slot", "--json", f"{out}/flagged.json"])
        raise AssertionError("a flagged book was processed")
    except SystemExit as e:
        assert e.code == 3, e.code
    assert open(book, "rb").read() == before and not os.path.exists(f"{out}/flagged.json")
    assert len(CALLS) - n == 1 and HEALTH_GETS == ["/v1/health"], (CALLS[n:], HEALTH_GETS)
    check = json.load(open(os.path.join(work, "content-check.json")))
    assert check["flagged"] and check["minor"] == "unclear", check
    CHECK.update(minor="no", reason="adults only")
    try:
        build_cbz_summary.main(["-i", book, "--config", cfg, "--comicinfo-only", "--content-check"])
        raise AssertionError("the cached flag was ignored")
    except SystemExit as e:
        assert e.code == 3 and len(CALLS) - n == 1, e.code
    os.remove(os.path.join(work, "content-check.json"))
    build_cbz_summary.main(["-i", book, "--config", cfg, "--comicinfo-only", "--content-check", "--json", f"{out}/ok.json"])
    assert os.path.exists(f"{out}/ok.json") and not json.load(open(os.path.join(work, "content-check.json")))["flagged"]

    # Without a vocabulary it says what to set.
    try:
        build_cbz_summary.main(["-i", book, "--config", cfg, "--tags-only", "--vocabulary", os.path.join(tmp, "x")])
        raise AssertionError("ran without a vocabulary")
    except SystemExit as e:
        assert "tag vocabulary" in str(e), e

    # --no-magi sends plain pages; --fresh and --clean start over and tidy up.
    n = len(CALLS)
    build_cbz_summary.main(["-i", book, "--config", cfg, "--no-magi", "--fresh", "--clean", "-o", f"{out}/plain.md"])
    texts = [c["messages"][-1]["content"][0]["text"] for c in CALLS[n:] if isinstance(c["messages"][-1]["content"], list)]
    assert len(texts) == 2 and not any("red boxes" in t for t in texts)
    assert not os.path.exists(work)

    # A magi.json from a --limit run covers only some pages: a full run must finish it, not reuse it.
    calls = []
    fake_magi = type(sys)("magi")
    fake_magi.detect = lambda cbz, out, repo, revision, **kw: calls.append((out, kw.get("limit")))
    sys.modules["magi"] = fake_magi
    work2 = os.path.join(tmp, "work2")
    os.makedirs(work2)
    with open(os.path.join(work2, "magi.json"), "w") as f:
        json.dump([magi_record("001"), magi_record("002")], f)
    a = build_cbz_summary.parse_args(["-i", book, "--work", work2])
    mcfg = {"magi": {"repo": "x/magiv3", "revision": "abc"}}
    assert build_cbz_summary.run_magi(a, mcfg, work2) == os.path.join(work2, "magi.json")
    assert calls == [(os.path.join(work2, "magi.json"), None)], calls
    del sys.modules["magi"]

    # The real detect, with every page already done: no model load (no torch needed), and a
    # --limit run must not shrink magi.json to its few pages.
    import magi
    full = [magi_record(f"{k:03d}") for k in (1, 2, 3)]
    with open(os.path.join(work2, "magi.json"), "w") as f:
        json.dump(full, f)
    got = magi.detect(book, os.path.join(work2, "magi.json"), "x/magiv3", "abc", limit=2)
    assert [r["page"] for r in got] == ["001", "002"], got
    kept = json.load(open(os.path.join(work2, "magi.json")))
    assert [r["page"] for r in kept] == ["001", "002", "003"], [r["page"] for r in kept]

    # The work folder follows the pages, not the file: rewriting ComicInfo.xml (as
    # --write-comicinfo does) or moving the book keeps it; different pages get another.
    key = build_cbz_summary.default_work(book)
    moved = os.path.join(tmp, "moved", "Tea Time 01.cbz")
    os.makedirs(os.path.dirname(moved))
    rezip(book, moved, "<ComicInfo><Summary>new</Summary></ComicInfo>")
    os.utime(moved, (1, 1))
    assert build_cbz_summary.default_work(moved) == key, (build_cbz_summary.default_work(moved), key)
    other = os.path.join(tmp, "moved", "other.cbz")
    with zipfile.ZipFile(other, "w") as z:
        z.writestr("pages/001.png", b"different page")
    assert os.path.basename(build_cbz_summary.default_work(other)).split("-")[-1] != key.split("-")[-1]

    # Without a configured model it says what to set.
    try:
        build_cbz_summary.main(["-i", book, "--no-magi"])
        raise AssertionError("ran without a model")
    except SystemExit as e:
        assert "no vision model configured" in str(e), e
    srv.shutdown()
    shutil.rmtree(tmp)
    print("ok")


main()
