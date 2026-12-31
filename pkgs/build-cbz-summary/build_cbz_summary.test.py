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
import contextlib
import hashlib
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
LEAVE_OUT = set()  # page labels the fake model leaves out of its next answer that has them
CHECK = {"verdict": "no", "reason": "no match"}
BAD_CHECKS = [0]  # how many of the next content-check answers are not JSON


NO_STORY = [False]  # the model finds nothing to tell in the pages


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
        c = body["messages"][-1]["content"]
        CALLS.append(body)
        if isinstance(c, list):
            labels = re.search(r"labels in order: ([^.]*)\.", c[0]["text"]).group(1).split(", ")
            left_out = LEAVE_OUT & set(labels)
            LEAVE_OUT.difference_update(left_out)
            text = page_answer([x for x in labels if x not in left_out])
        elif "Check it " in c:
            text = json.dumps(CHECK) if not BAD_CHECKS[0] else "Let me think about the characters."
            BAD_CHECKS[0] = max(0, BAD_CHECKS[0] - 1)
        elif c.startswith("You tag a manga"):
            text = json.dumps({
                "present": [{"tag": "Green Tea", "confidence": "certain", "pages": "001", "evidence": "matcha"},
                            {"tag": "Cooking", "confidence": "likely", "pages": "002", "evidence": "a pot"},
                            {"tag": "Magiv", "confidence": "certain", "pages": "001", "evidence": "guessed"},
                            {"tag": "Flagged", "confidence": "certain", "pages": "001", "evidence": "guessed"}],
                "contradicted": [{"tag": "No Cooking", "pages": "002", "evidence": "Ann cooks dinner"},
                                 {"tag": "Flagged", "pages": "002", "evidence": "guessed"}]})
        elif "Which of these pairs are the SAME person" in c:
            text = json.dumps({"merges": []})
        elif NO_STORY[0] and c.startswith(("Screenplay (", "Scene-by-scene")):
            text = json.dumps({"scenes": []} if c.startswith("Screenplay (") else
                              {"synopsis": "", "chapters": [], "themes": [], "keywords": []})
        elif c.startswith("Screenplay ("):
            text = json.dumps({"scenes": [{"pages": "1-3", "setting": "a kitchen",
                                           "summary": 'ANN serves BOB tea, three times. "THANKS, ANN!"'}]})
        else:
            text = json.dumps({"synopsis": "ANN and BOB share tea.", "chapters": [],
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


def check_series_cast(tmp, cfg, book, magi):
    """--series-cast through the whole tool: a new directory, one partly read before linking was
    on, a chapter that did not pass the check, and the same author's other directory."""
    question = "Check it for one thing only."
    conf = os.path.join(tmp, "series.toml")
    with open(cfg) as f, open(conf, "w") as g:
        g.write(f.read() + f'[check]\nprompt = "{question}"\n')
    info = "<ComicInfo><Series>{}</Series><Writer>Example Author</Writer><Manga>Yes</Manga></ComicInfo>"

    def read(folder, n, *extra, series="Varies"):
        cbz = os.path.join(tmp, folder, f"Tea {n:02d}.cbz")
        os.makedirs(os.path.dirname(cbz), exist_ok=True)
        if not os.path.exists(cbz):
            rezip(book, cbz, info.format(series + str(n)))
        try:
            build_cbz_summary.main(["-i", cbz, "--config", conf, "--magi", magi, "--sidecars", "--content-check",
                                    "-o", os.path.join(tmp, "series.md"), *extra])
        except SystemExit as e:
            assert e.code == 3, e.code
        return cbz

    def doc(folder, n):
        with open(os.path.join(tmp, folder, ".screenplay", f"Tea {n:02d}.json")) as f:
            return json.load(f)

    def ids(folder, n):
        return {p["name"]: p.get("series_id") for p in doc(folder, n)["cast"].values()}

    def registry(folder):
        with open(os.path.join(tmp, folder, ".series-cast", folder.replace(" ", "_") + ".json")) as f:
            return json.load(f)

    # A new directory. The Series field differs between its chapters.
    read("Tea Vol 1", 1, "--series-cast")
    before = len(CALLS)
    read("Tea Vol 1", 2, "--series-cast")
    # The model reads each chapter without being shown the earlier cast.
    asked = " ".join(part.get("text", "") for c in CALLS[before:] if isinstance(c["messages"][-1]["content"], list)
                     for part in c["messages"][-1]["content"])
    assert "transcribe" in asked.lower() and "=SERIES" not in asked and "REFERENCE" not in asked and "S1" not in asked
    first = ids("Tea Vol 1", 1)
    assert set(first) == {"Ann", "Bob"} and all(first.values()) and ids("Tea Vol 1", 2) == first, first
    assert doc("Tea Vol 1", 1)["author"] == "author_example"

    # The second pass asks about each chapter's text twice, once; everyone here is named and linked.
    before, reg = len(CALLS), registry("Tea Vol 1")
    for _ in range(2):
        build_cbz_summary.main(["--series-cast-second-pass", os.path.join(tmp, "Tea Vol 1"), "--config", conf])
    asked = [c["messages"][-1]["content"] for c in CALLS[before:]]
    assert len(asked) == 4 and all(isinstance(text, str) and "- C1: Ann" in text for text in asked), asked
    assert [b["linked"] for b in registry("Tea Vol 1")["books"]] == [
        b["linked"] for b in reg["books"]]

    # Read before linking was on: chapters 1 and 2, and 3, which is flagged. The CBZ of 1 is no
    # longer here (the batch deletes its copy). No page of theirs is read again.
    old = read("Tea Vol 2", 1)
    read("Tea Vol 2", 2)
    CHECK["verdict"] = "yes"
    read("Tea Vol 2", 3)
    CHECK["verdict"] = "no"
    os.remove(old)
    before = len(CALLS)
    read("Tea Vol 2", 4, "--series-cast")
    pages = [c for c in CALLS[before:] if isinstance(c["messages"][-1]["content"], list)]
    labels = [re.search(r"labels in order: ([^.]*)", c["messages"][-1]["content"][0]["text"])[1] for c in pages]
    assert sorted(", ".join(labels).split(", ")) == ["001", "002", "003"], labels
    reg = registry("Tea Vol 2")
    assert [b["source"] for b in reg["books"]] == ["Tea 01.cbz", "Tea 02.cbz", "Tea 04.cbz"], reg["books"]
    assert ids("Tea Vol 2", 1) == ids("Tea Vol 2", 2) == ids("Tea Vol 2", 4), ids("Tea Vol 2", 4)
    assert not any(ids("Tea Vol 2", 3).values())

    # A finished chapter run again with linking on is matched, not given new people.
    shutil.rmtree(os.path.join(tmp, "Tea Vol 2", ".series-cast"))
    read("Tea Vol 2", 2, "--series-cast")
    assert len(registry("Tea Vol 2")["characters"]) == 2, registry("Tea Vol 2")["characters"]

    # The directories stay separate, though the author is the same.
    assert [b["source"] for b in registry("Tea Vol 1")["books"]] == ["Tea 01.cbz", "Tea 02.cbz"]

    # A chapter checked with an older question waits until it passes the current one.
    shutil.rmtree(os.path.join(tmp, "Tea Vol 2", ".series-cast"))
    path = os.path.join(tmp, "Tea Vol 2", ".screenplay", "Tea 01.json")
    stale = doc("Tea Vol 2", 1)
    stale["content_check"]["question_sha"] = "older"
    with open(path, "w") as f:
        json.dump(stale, f)
    read("Tea Vol 2", 4, "--series-cast")
    assert "Tea 01.cbz" not in [b["source"] for b in registry("Tea Vol 2")["books"]]


def check_versions(tmp, cfg, book, magi):
    """--refresh makes again only what was made with something else, and nothing the second time."""
    folder = os.path.join(tmp, "Refresh")
    os.makedirs(folder)
    cbz = os.path.join(folder, "Tea 01.cbz")
    shutil.copy(book, cbz)
    vocab = os.path.join(folder, "vocab.json")
    conf = os.path.join(folder, "refresh.toml")

    def settings(question="Check it for one thing.", model="fake-vision", tag="Tea", rules="", sfx="Bonk"):
        with open(vocab, "w") as f:
            json.dump({"version": 1, "tags": {tag: {"description": "tea is drunk"}}}, f)
        with open(cfg) as f, open(conf, "w") as g:
            url = re.search(r'url = "([^"]*)"', f.read())[1]
            g.write(f'[llm]\nurl = "{url}"\nmodel = "{model}"\n[magi]\nsound_effects = "{sfx}"\n'
                    f'[check]\nprompt = "{question}"\n[tags]\nvocabulary = "{vocab}"\nprompt_rules = ["{rules}"]\n')

    def run(*extra):
        """What was asked of the model, and the exit code."""
        n, code = len(CALLS), 0
        try:
            build_cbz_summary.main(["-i", cbz, "--config", conf, "--magi", magi, "--sidecars", "--content-check",
                                    "--write-comicinfo", "--write-tags", "--series-cast", "--refresh",
                                    "-o", os.path.join(folder, "out.md"), *extra])
        except SystemExit as e:
            code = e.code
        kinds = set()
        for c in CALLS[n:]:
            text = c["messages"][-1]["content"]
            kinds.add("pages" if isinstance(text, list) else "tags" if text.startswith("You tag") else
                      "check" if "Check it" in text else "summary")
        return kinds, code

    def saved():
        with open(os.path.join(folder, ".screenplay", "Tea 01.json")) as f:
            return json.load(f)

    everything = {"pages", "summary", "check", "tags"}
    settings()
    assert run("--record-input", "rules=abc") == (everything, 0)
    first = saved()["made_with"]
    assert set(first) == {"magiv", "pages", "summary", "check", "tags", "inputs"} and first["inputs"] == {"rules": "abc"}
    # Nothing changed, whether or not the work folder is still there; where the settings came from
    # and the tool's own version do not count.
    real, build_cbz_summary.VERSION = build_cbz_summary.VERSION, "99"
    assert run("--record-input", "rules=def") == (set(), 0) and saved()["made_with"]["inputs"] == {"rules": "def"}
    build_cbz_summary.VERSION = real
    shutil.rmtree(os.path.join(tmp, "cache"))
    assert run() == (set(), 0)
    # What the second pass added to the registry survives a refresh that reads nothing.
    reg = os.path.join(folder, ".series-cast", "Refresh.json")
    with open(reg) as f:
        doc = json.load(f)
    doc["books"][0]["called"] = [{"name": "HONEY", "kind": "pet", "who": "C1", "by": ["C2"], "quote": "Honey!"}]
    with open(reg, "w") as f:
        json.dump(doc, f)
    # Another question: only the check, and the flag goes on and off again.
    CHECK["verdict"] = "yes"
    settings(question="Check it for something else.")
    assert run() == ({"check"}, 3) and saved()["content_check"]["flagged"]
    with zipfile.ZipFile(cbz) as z:
        assert "Flagged" in z.read("ComicInfo.xml").decode()
    CHECK["verdict"] = "no"
    settings(question="Check it more loosely.")
    assert run() == ({"check"}, 0) and not saved()["content_check"]["flagged"]
    with zipfile.ZipFile(cbz) as z:
        assert "Flagged" not in z.read("ComicInfo.xml").decode()
    with open(reg) as f:  # a flagged chapter leaves the registry; one that is fine again comes back
        assert [b["source"] for b in json.load(f)["books"]] == ["Tea 01.cbz"]
    with open(reg, "w") as f:
        json.dump(doc, f)
    # The vocabulary or its rules: only the tags.
    settings(question="Check it more loosely.", tag="Green Tea")
    assert run() == ({"tags"}, 0)
    settings(question="Check it more loosely.", tag="Green Tea", rules="Only when drunk.")
    assert run() == ({"tags"}, 0) and run() == (set(), 0)
    with open(reg) as f:
        assert json.load(f)["books"][0]["called"][0]["name"] == "HONEY"
    # The summary's own version: no page, and as it comes out the same here, no check or tags.
    build_cbz_summary.SUMMARY_VERSION += "x"
    assert run() == ({"summary"}, 0) and run() == (set(), 0)
    # How pages are read: everything. A run that stopped halfway goes on instead of beginning again.
    build_cbz_summary.PAGES_VERSION += "x"
    LEAVE_OUT.clear()
    real, build_cbz_summary.check_content = build_cbz_summary.check_content, lambda *a: (_ for _ in ()).throw(SystemExit(75))
    kinds, code = run()
    build_cbz_summary.check_content = real
    assert "pages" in kinds and code == 75
    kinds, code = run()
    assert "pages" not in kinds and "check" in kinds and code == 0, kinds
    assert run() == (set(), 0)
    # A sidecar from before this was kept is made again once.
    path = os.path.join(folder, ".screenplay", "Tea 01.json")
    old = saved()
    del old["made_with"]
    with open(path, "w") as f:
        json.dump(old, f)
    shutil.rmtree(os.path.join(tmp, "cache"))
    assert run()[0] == everything and run() == (set(), 0)
    # A book with no story (a volume's cover and front matter): the check judges the pages, the book is
    # finished, and it is not marked as summarized. The check can still flag it.
    NO_STORY[0] = True
    build_cbz_summary.SUMMARY_VERSION += "x"
    n = len(CALLS)
    assert run() == ({"summary", "check", "tags"}, 0) and run() == (set(), 0)
    asked = [c["messages"][-1]["content"] for c in CALLS[n:]]
    assert any("Check it" in c and "[page 001]" in c for c in asked if isinstance(c, str)), asked
    settings(question="Check it once more.", tag="Green Tea", rules="Only when drunk.")
    CHECK["verdict"] = "yes"
    assert run() == ({"check"}, 3) and saved()["content_check"]["flagged"]
    CHECK["verdict"] = "no"
    # A longer book without a story was summarized badly: nothing is written.
    real, build_cbz_summary.MAX_FRONT_MATTER = build_cbz_summary.MAX_FRONT_MATTER, 2
    settings(question="Check it a last time.", tag="Green Tea", rules="Only when drunk.")
    assert "needs the story summary" in str(run()[1])
    build_cbz_summary.MAX_FRONT_MATTER, NO_STORY[0] = real, False
    build_cbz_summary.SUMMARY_VERSION += "x"
    assert run()[1] == 0
    # Without --refresh a finished book is left as it is.
    settings(question="Check it more loosely.", tag="Green Tea", rules="Only when drunk.", sfx="Fwoosh")
    shutil.rmtree(os.path.join(tmp, "cache"))
    n = len(CALLS)
    build_cbz_summary.main(["-i", cbz, "--config", conf, "--magi", magi, "--sidecars", "-o", os.path.join(folder, "o.md")])
    assert len(CALLS) == n
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        build_cbz_summary.main(["--versions", "--config", conf])
    assert set(json.loads(out.getvalue())) == {"magiv", "pages", "summary", "check", "tags", "names"}


# What the model is told, for each version. When this fails: if the change can give other output for
# the same book, raise that version in build_cbz_summary.py (every book is then done again
# for that part); then put the new number and hash here.
PROMPTS = {"PAGES": ("2", "a0c664f205ac"), "SUMMARY": ("1", "2f62218c1dab"), "CHECK": ("1", "6c97b3f0adc4"),
           "TAGS": ("1", "3d83a2b3ceb1"), "NAMES": ("4", "23fa8c2ebf23")}


def check_prompts():
    sp = build_cbz_summary.screenplay
    texts = {"PAGES": (sp.SYSTEM, sp.PAGE_SCHEMA, sp.COMPACT_SCHEMA, sp.MAGI_RULES, sp.MERGE_PROMPT,
                       sp.people.SAME_PROMPT),
             "SUMMARY": (sp.SUMMARY_SYSTEM, sp.SCENES_PROMPT, sp.INDEX_PROMPT, sp.REWRITE_PROMPT),
             "CHECK": (build_cbz_summary.CHECK_SYSTEM, build_cbz_summary.guard.CHECK_PROMPT),
             "TAGS": (build_cbz_summary.TAG_SYSTEM, build_cbz_summary.tags.TAG_PROMPT),
             "NAMES": (build_cbz_summary.cast_links.SYSTEM, build_cbz_summary.cast_links.PROMPT,
                       build_cbz_summary.cast_links.cast_partners.HEADS_PROMPT)}
    now = {k: (getattr(build_cbz_summary, k + "_VERSION"), hashlib.sha256("\0".join(v).encode()).hexdigest()[:12])
           for k, v in texts.items()}
    assert now == PROMPTS, f"a prompt or version changed (see the comment above PROMPTS): {now}"


def main():
    check_prompts()
    tmp = tempfile.mkdtemp(prefix="build-cbz-summary-test-")
    os.environ.update({"XDG_CONFIG_HOME": os.path.join(tmp, "config"), "XDG_CACHE_HOME": os.path.join(tmp, "cache"),
                       "LEMONADE_API_KEY": "test-key"})
    # Never this machine's installed config: its content check question and models are private
    # and change. The path is read when the module loads, so an environment variable is too late.
    build_cbz_summary.SYSTEM_CONFIG = os.path.join(tmp, "none.toml")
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

    check_series_cast(tmp, cfg, book, magi)
    check_versions(tmp, cfg, book, magi)
    CALLS.clear()

    out = os.path.join(tmp, "out")
    build_cbz_summary.main(["-i", book, "--config", cfg, "--magi", magi, "--cast", f"{out}/cast.md",
                            "--summary", f"{out}/summary.md", "--json", f"{out}/book.json"])

    md = open(os.path.join(tmp, "Tea Time 01.md")).read()  # -o defaults to the book's name
    assert "### Page 001" in md and "### Page 003" in md, md[:500]
    assert "> **Bob**: Thanks, Ann." in md and "> **Ann**: Here you go, Bob!" in md, md
    assert "SFX: clink" in md and "## Story summary" in md and "Ann and Bob share tea." in md, md
    assert '"THANKS, ANN!"' in md, md
    cast = open(f"{out}/cast.md").read()
    assert "**Ann** (3 lines)" in cast and "**Bob** (3 lines)" in cast and "long red hair" in cast, cast
    summary = open(f"{out}/summary.md").read()
    assert summary.startswith("# Tea Time 01.cbz") and "Ann serves Bob tea" in summary, summary
    assert "---" not in summary.splitlines()[:3], summary
    doc = json.load(open(f"{out}/book.json"))
    assert len(doc["pages"]) == 3 and doc["cast"]["C2"]["name"] == "Bob" and doc["index"]["keywords"] == ["tea"]

    page_calls = [c for c in CALLS if isinstance(c["messages"][-1]["content"], list)]
    assert len(page_calls) == 2, len(page_calls)  # two pages per call
    assert all(c["model"] == "fake-vision" for c in CALLS)
    summary_calls = [c for c in CALLS if isinstance(c["messages"][-1]["content"], str)]
    assert any("Match the source's register and tone" in c["messages"][0]["content"] for c in summary_calls)
    # Without --thinking every request turns thinking off (some servers think by default).
    assert all(c.get("chat_template_kwargs") == {"enable_thinking": False} for c in CALLS), CALLS[0].keys()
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
    # A saved page whose label is none of the book's (an older version cut labels at the first space)
    # is dropped on resume, not kept as a fourth page.
    with open(os.path.join(work, "pages.raw.jsonl"), "a") as f:
        f.write(json.dumps({"page": "[Example", "kind": "Q", "panels": []}) + "\n")
    build_cbz_summary.main(["-i", book, "--config", cfg, "--magi", magi, "-o", f"{out}/again.md"])
    pages = [json.loads(ln)["page"] for ln in open(os.path.join(work, "pages.jsonl"))]
    assert len(pages) == 3 and "[Example" not in pages, pages
    # A page the model leaves out of its answer is sent again, and the book keeps its page order
    # (it used to be dropped: the screenplay skipped it).
    LEAVE_OUT.add("001")
    n = len(CALLS)
    build_cbz_summary.main(["-i", book, "--config", cfg, "--magi", magi, "--fresh", "-o", f"{out}/leftout.md"])
    sent = [re.search(r"labels in order: ([^.]*)\.", c["messages"][-1]["content"][0]["text"]).group(1)
            for c in CALLS[n:] if isinstance(c["messages"][-1]["content"], list)]
    assert sent == ["001, 002", "001, 003"], sent
    pages = [json.loads(ln)["page"] for ln in open(os.path.join(work, "pages.jsonl"))]
    assert pages == ["001", "002", "003"], pages
    # Older saved screenplays have all-caps resolved names. A summary-only rerun fixes
    # labels and narrative without changing verbatim dialogue or reading the pages again.
    spath, ppath = os.path.join(work, "summary.json"), os.path.join(work, "pages.jsonl")
    saved = json.load(open(spath))
    for person in saved["cast"].values():
        if person.get("name"):
            person["name"] = person["name"].upper()
    json.dump(saved, open(spath, "w"))
    old_pages = [json.loads(line) for line in open(ppath)]
    for page in old_pages:
        for panel in page["panels"]:
            panel["characters"] = [s.upper() for s in panel["characters"]]
            panel["description"] = panel["description"].replace("Ann", "ANN").replace("Bob", "BOB")
            for line in panel["dialogue"]:
                line["speaker"] = line["speaker"].upper()
    with open(ppath, "w") as f:
        for page in old_pages:
            f.write(json.dumps(page) + "\n")
    n = len(CALLS)
    build_cbz_summary.main(["-i", book, "--config", cfg, "--summary-only", "-o", f"{out}/resummary.md"])
    assert len(CALLS) - n == 2 and "Ann and Bob share tea." in open(f"{out}/resummary.md").read()
    redone = json.loads(open(ppath).readline())["panels"][0]
    assert redone["dialogue"][0]["speaker"] == "Ann"
    assert redone["dialogue"][0]["text"] == old_pages[0]["panels"][0]["dialogue"][0]["text"]
    assert "Ann hands Bob" in redone["description"]

    # ComicInfo.xml from the finished run, without the model: a dry run first, then for real.
    n = len(CALLS)
    before = open(book, "rb").read()
    build_cbz_summary.main(["-i", book, "--config", cfg, "--comicinfo-only", "--dry-run"])
    assert open(book, "rb").read() == before and len(CALLS) == n
    build_cbz_summary.main(["-i", book, "--config", cfg, "--comicinfo-only"])
    with zipfile.ZipFile(book) as z:
        ci = z.read("ComicInfo.xml").decode()
    assert "<Characters>Ann, Bob</Characters>" in ci and "Ann and Bob share tea." in ci, ci
    assert "<Tags>AI Summary</Tags>" in ci, ci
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
            "Magiv": {"description": "panel analysis completed", "removable": True},
            "AI Summary": {"description": "summary completed", "removable": True},
            "Flagged": {"description": "requires content review", "removable": True},
            "Comedy": {"description": "played for laughs", "field": "Genre"}}}, f)
    with open(cfg, "a") as f:
        f.write(f'[tags]\nvocabulary = "{vocab}"\nprompt_rules = ["Count tea only when it is drunk."]\n')
    with zipfile.ZipFile(book) as z:
        xml = z.read("ComicInfo.xml").decode()
    xml = xml.replace("<Tags>AI Summary</Tags>", "<Tags>Spectacles, No Cooking, Misc, Mystery, AI Summary</Tags>")
    xml = xml.replace("<Notes>", "<Genre>comedy</Genre><Notes>")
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
    assert "panel analysis completed" not in tag_calls[0]["messages"][-1]["content"]
    assert "requires content review" not in tag_calls[0]["messages"][-1]["content"]
    assert open(book, "rb").read() == before and os.path.exists(os.path.join(work, "tags.json"))
    build_cbz_summary.main(["-i", book, "--config", cfg, "--tags-only", "--remove-tags", "--dry-run"])
    assert open(book, "rb").read() == before and len(CALLS) - n == 1  # answer reused
    build_cbz_summary.main(["-i", book, "--config", cfg, "--tags-only", "--remove-tags"])
    ci = info()
    assert "<Tags>Glasses, Mystery, AI Summary, Green Tea, Tea</Tags>" in ci and "<Genre>Comedy</Genre>" in ci, ci
    assert "Magiv" not in ci and "Flagged" not in ci, ci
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
        f.write('[check]\nprompt = "Check it for one thing only: whether it needs review."\n')
    # Flagged checks change only the review tag when writing is enabled. Dry runs do not
    # modify the archive, and a cached flagged verdict remains flagged until a clean recheck.
    CHECK.update(verdict="unclear", reason="the evidence is ambiguous")
    before, n = open(book, "rb").read(), len(CALLS)
    try:
        build_cbz_summary.main(["-i", book, "--config", cfg, "--comicinfo-only", "--content-check",
                                "--share", "free-slot", "--dry-run", "--json", f"{out}/flagged.json"])
        raise AssertionError("a flagged book was processed")
    except SystemExit as e:
        assert e.code == 3, e.code
    assert open(book, "rb").read() == before and os.path.exists(f"{out}/flagged.json")
    assert len(CALLS) - n == 1 and HEALTH_GETS == ["/v1/health"], (CALLS[n:], HEALTH_GETS)
    check = json.load(open(os.path.join(work, "content-check.json")))
    assert check["flagged"] and check["verdict"] == "unclear", check
    try:
        build_cbz_summary.main(["-i", book, "--config", cfg, "--tags-only", "--content-check"])
        raise AssertionError("a flagged book was processed")
    except SystemExit as e:
        assert e.code == 3 and open(book, "rb").read() == before
    CHECK.update(verdict="no", reason="no match")
    original_fields = build_cbz_summary.comicinfo.current(build_cbz_summary.comicinfo.read(book))
    try:
        build_cbz_summary.main(["-i", book, "--config", cfg, "--comicinfo-only", "--content-check"])
        raise AssertionError("the cached flag was ignored")
    except SystemExit as e:
        assert e.code == 3 and len(CALLS) - n == 1, e.code
    flagged_fields = build_cbz_summary.comicinfo.current(build_cbz_summary.comicinfo.read(book))
    assert flagged_fields["Tags"] == original_fields["Tags"] + ", Flagged"
    assert {k: v for k, v in flagged_fields.items() if k != "Tags"} == \
           {k: v for k, v in original_fields.items() if k != "Tags"}
    # Tag inference cannot clear the flag; a dry or read-only clean check cannot either.
    build_cbz_summary.main(["-i", book, "--config", cfg, "--tags-only", "--remove-tags", "--retag"])
    assert "Flagged" in info()
    os.remove(os.path.join(work, "content-check.json"))
    before = open(book, "rb").read()
    build_cbz_summary.main(["-i", book, "--config", cfg, "--comicinfo-only", "--content-check", "--dry-run"])
    assert open(book, "rb").read() == before and "Flagged" in info()
    build_cbz_summary.main(["-i", book, "--config", cfg, "--tags-only", "--content-check"])
    assert open(book, "rb").read() == before and "Flagged" in info()
    build_cbz_summary.main(["-i", book, "--config", cfg, "--comicinfo-only", "--content-check", "--json", f"{out}/ok.json"])
    assert os.path.exists(f"{out}/ok.json") and not json.load(open(os.path.join(work, "content-check.json")))["flagged"]
    assert "Flagged" not in info()
    # Older cached checks without the generic verdict field are rechecked.
    check_path = os.path.join(work, "content-check.json")
    old_check = json.load(open(check_path))
    del old_check["verdict"]
    old_check["flagged"] = True
    with open(check_path, "w") as f:
        json.dump(old_check, f)
    n = len(CALLS)
    build_cbz_summary.main(["-i", book, "--config", cfg, "--comicinfo-only", "--content-check"])
    assert len(CALLS) == n + 1 and not json.load(open(check_path))["flagged"]
    marker_book = os.path.join(tmp, "marker.cbz")
    shutil.copyfile(book, marker_book)
    original = open(marker_book, "rb").read()
    build_cbz_summary.main(["-i", marker_book, "--mark-flagged", "--dry-run"])
    assert open(marker_book, "rb").read() == original
    build_cbz_summary.main(["-i", marker_book, "--mark-flagged"])
    assert "Flagged" in zipfile.ZipFile(marker_book).read("ComicInfo.xml").decode()
    # The check can use its own model; a new model or a new question asks again, else the
    # cached answer stands.
    n = len(CALLS)
    build_cbz_summary.main(["-i", book, "--config", cfg, "--comicinfo-only", "--content-check", "--check-model", "checker"])
    assert [c["model"] for c in CALLS[n:]] == ["checker"], CALLS[n:]
    assert CALLS[n]["temperature"] == 0, CALLS[n]["temperature"]  # one summary, one verdict
    # An answer that isn't JSON is asked again with some sampling, or it would come back the same.
    BAD_CHECKS[0] = 1
    os.remove(os.path.join(work, "content-check.json"))
    m = len(CALLS)
    build_cbz_summary.main(["-i", book, "--config", cfg, "--comicinfo-only", "--content-check", "--check-model", "checker"])
    assert [c["temperature"] for c in CALLS[m:]] == [0, 0.3], [c["temperature"] for c in CALLS[m:]]
    n = len(CALLS) - 1
    assert json.load(open(os.path.join(work, "content-check.json")))["model"] == "checker"
    build_cbz_summary.main(["-i", book, "--config", cfg, "--comicinfo-only", "--content-check", "--check-model", "checker"])
    assert len(CALLS) - n == 1
    stricter = os.path.join(tmp, "stricter.toml")
    with open(stricter, "w") as f:
        f.write('[check]\nprompt = "Check it for one thing only: whether it needs a stricter review."\n'
                'model = "checker"\n')
    build_cbz_summary.main(["-i", book, "--config", cfg, "--config", stricter, "--comicinfo-only", "--content-check"])
    assert [c["model"] for c in CALLS[n:]] == ["checker", "checker"], CALLS[n:]
    assert "stricter review" in json.dumps(CALLS[-1]), CALLS[-1]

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

    # "gpu" is torch's "cuda" (its ROCm builds use the same name); other names pass through.
    import magi
    assert [magi.torch_device(d) for d in ("gpu", "cpu", "cuda:1")] == ["cuda", "cpu", "cuda:1"]

    # The real detect, with every page already done: no model load (no torch needed), and a
    # --limit run must not shrink magi.json to its few pages.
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

    # ---------- sidecars: .magiv/ and .screenplay/ beside the book ----------
    sidecar = build_cbz_summary.sidecar
    lib = os.path.join(tmp, "lib")
    os.makedirs(lib)
    lbook = os.path.join(lib, "Tea Time 01.cbz")
    shutil.copy(book, lbook)
    side = sidecar.paths(lbook)
    runs = []

    def detect(cbz, out, repo, revision, **kw):
        runs.append(revision)
        with open(out, "w") as f:
            json.dump([magi_record(f"{k:03d}") for k in (1, 2, 3)], f)
    fake_magi = type(sys)("magi")
    fake_magi.detect = detect
    sys.modules["magi"] = fake_magi

    def config(revision):
        path = os.path.join(tmp, f"side-{revision}.toml")
        with open(path, "w") as f:
            f.write(open(cfg).read().replace("[magi]\n", f'[magi]\nrepo = "x/magiv3"\nrevision = "{revision}"\n'))
        return path
    w = {k: os.path.join(tmp, f"side-work-{k}") for k in range(1, 7)}

    # --magi-only runs the detector, writes .magiv/BOOK.json (group-writable) and reads no page.
    n = len(CALLS)
    before = open(lbook, "rb").read()
    build_cbz_summary.main(["-i", lbook, "--config", config("rev1"), "--sidecars", "--magi-only",
                            "--write-comicinfo", "--dry-run", "--work", w[1]])
    assert open(lbook, "rb").read() == before
    build_cbz_summary.main(["-i", lbook, "--config", config("rev1"), "--sidecars", "--magi-only",
                            "--write-comicinfo", "--work", w[1]])
    assert "Magiv" in zipfile.ZipFile(lbook).read("ComicInfo.xml").decode()
    assert runs == ["rev1"] and len(CALLS) == n, (runs, len(CALLS) - n)
    mdoc = json.load(open(side["magiv"]))
    assert mdoc["format"] == sidecar.MAGIV_FORMAT and mdoc["revision"] == "rev1", mdoc
    assert mdoc["book_key"] == build_cbz_summary.book_key(lbook) and len(mdoc["pages"]) == 3
    assert os.stat(side["magiv"]).st_mode & 0o060 == 0o060

    # A report-mode detector may have left only the sidecar; a later full write
    # recognizes it and adds Magiv as well as AI Summary.
    with zipfile.ZipFile(lbook) as z:
        xml = z.read("ComicInfo.xml").decode().replace(", Magiv", "")
    rezip(lbook, lbook + ".new", xml)
    os.replace(lbook + ".new", lbook)
    build_cbz_summary.main(["-i", lbook, "--config", config("rev1"), "--sidecars", "--work", w[1],
                            "--write-comicinfo", "--suggest-tags", "-o", os.path.join(tmp, "side.md")])
    assert runs == ["rev1"], runs
    assert "Magiv" in zipfile.ZipFile(lbook).read("ComicInfo.xml").decode()
    sdoc = json.load(open(side["screenplay"]))
    assert sdoc["format"] == sidecar.SCREENPLAY_FORMAT and sdoc["book_key"] == mdoc["book_key"]
    assert sdoc["magiv"] == {"revision": "rev1", "file": "../.magiv/Tea Time 01.json"}, sdoc["magiv"]
    assert len(sdoc["pages"]) == 3 and sdoc["index"]["synopsis"] == "Ann and Bob share tea."
    assert {c["name"] for c in sdoc["cast"].values()} == {"Ann", "Bob"} and sdoc["tag_answers"]["present"]
    # BOOK.md is the screenplay with its summary, then the tags found only likely (not added to
    # ComicInfo.xml), marked so; a certain one is not listed there.
    md = open(side["markdown"]).read()
    base = open(os.path.join(w[1], "screenplay.md")).read()
    assert md.startswith(base), md[:200]
    tail = md[len(base):]
    assert "## Tags found only likely" in tail and "- Cooking (only likely; 002): a pot" in tail, tail
    assert "Green Tea" not in tail, tail

    # With the cache gone, the .screenplay file restores the work folder exactly: the tag
    # answers still apply (no model call) and a full run reads no page again.
    n = len(CALLS)
    build_cbz_summary.main(["-i", lbook, "--config", config("rev1"), "--sidecars", "--work", w[2],
                            "--tags-only", "--suggest-tags"])
    assert len(CALLS) == n, len(CALLS) - n
    for name in ("summary.json", "pages.jsonl", "screenplay.md"):
        assert open(os.path.join(w[1], name)).read() == open(os.path.join(w[2], name)).read(), name
    build_cbz_summary.main(["-i", lbook, "--config", config("rev1"), "--sidecars", "--work", w[3],
                            "-o", os.path.join(tmp, "side3.md")])
    assert len(CALLS) == n and runs == ["rev1"], (len(CALLS) - n, runs)
    # --summary-only from a restored folder redoes the summary and keeps the Magiv3 record.
    build_cbz_summary.main(["-i", lbook, "--config", config("rev1"), "--sidecars", "--work", w[3],
                            "--summary-only", "--no-sidecar-markdown"])
    assert len(CALLS) > n and json.load(open(side["screenplay"]))["magiv"]["revision"] == "rev1"
    assert not os.path.exists(side["markdown"])  # --no-sidecar-markdown skips (and drops) it

    # Another Magiv3 revision, or other pages, make the .magiv file stale: the detector runs.
    build_cbz_summary.main(["-i", lbook, "--config", config("rev2"), "--sidecars", "--magi-only", "--work", w[4]])
    assert runs == ["rev1", "rev2"] and json.load(open(side["magiv"]))["revision"] == "rev2", runs
    other_lib = os.path.join(tmp, "lib2")
    os.makedirs(os.path.join(other_lib, ".magiv"))
    obook = os.path.join(other_lib, "Tea Time 01.cbz")
    with zipfile.ZipFile(obook, "w") as z:
        for k in (1, 2, 3):
            buf = io.BytesIO()
            Image.new("RGB", (200, 300), (k, 0, 0)).save(buf, "PNG")
            z.writestr(f"pages/{k:03d}.png", buf.getvalue())
    shutil.copy(side["magiv"], sidecar.paths(obook)["magiv"])
    build_cbz_summary.main(["-i", obook, "--config", config("rev2"), "--sidecars", "--magi-only", "--work", w[5]])
    assert runs == ["rev1", "rev2", "rev2"], runs
    # A .magiv file with a record for only some of the pages (before page labels kept the dots in
    # "Vol 1.1 - 002.png", a whole book became one page) is made again.
    short = json.load(open(side["magiv"]))
    short["pages"] = short["pages"][:1]
    sidecar.write(side["magiv"], json.dumps(short))
    build_cbz_summary.main(["-i", lbook, "--config", config("rev2"), "--sidecars", "--magi-only", "--work", w[5]])
    assert runs == ["rev1", "rev2", "rev2", "rev2"] and len(json.load(open(side["magiv"]))["pages"]) == 3, runs

    # --magi takes a .magiv file as it is, and the pages are read with the marks.
    n = len(CALLS)
    build_cbz_summary.main(["-i", lbook, "--config", cfg, "--magi", side["magiv"], "--work", w[6],
                            "-o", os.path.join(tmp, "side6.md")])
    texts = [c["messages"][-1]["content"][0]["text"] for c in CALLS[n:] if isinstance(c["messages"][-1]["content"], list)]
    assert texts and all("red" in t for t in texts), texts[:1]

    # A positive verdict writes the new summary and retains sidecars for review.
    previous_xml = zipfile.ZipFile(lbook).read("ComicInfo.xml").decode().replace("Ann and Bob share tea.", "Earlier summary")
    assert "Ann and Bob share tea." not in previous_xml
    rezip(lbook, lbook + ".new", previous_xml)
    os.replace(lbook + ".new", lbook)
    CHECK.update(verdict="yes", reason="review requested")
    try:
        build_cbz_summary.main(["-i", lbook, "--config", config("rev2"), "--sidecars", "--work", w[3],
                                "--comicinfo-only", "--content-check"])
        raise AssertionError("a flagged book was processed")
    except SystemExit as e:
        assert e.code == 3, e.code
    xml = zipfile.ZipFile(lbook).read("ComicInfo.xml").decode()
    assert "Flagged" in xml and "Ann and Bob share tea." in xml
    assert os.path.exists(side["magiv"]) and os.path.exists(side["screenplay"]) and os.path.exists(side["markdown"])
    assert "Ann and Bob share tea." in open(side["markdown"]).read()
    CHECK.update(verdict="no", reason="no match")
    del sys.modules["magi"]

    # Partial and no-summary runs must not claim a finished AI summary.
    for flags in (["--limit", "1"], ["--no-summary"]):
        partial = os.path.join(tmp, "partial-" + flags[0][2:] + ".cbz")
        rezip(book, partial, "<ComicInfo><Tags>Existing</Tags></ComicInfo>")
        build_cbz_summary.main(["-i", partial, "--config", cfg, "--no-magi", "--write-comicinfo",
                                "--work", partial + ".work", "-o", partial + ".md"] + flags)
        assert b"AI Summary" not in zipfile.ZipFile(partial).read("ComicInfo.xml")

    # An incomplete detector output cannot mark a book finished.
    partial_magi = os.path.join(tmp, "partial-magi.json")
    json.dump([magi_record("001")], open(partial_magi, "w"))
    partial = os.path.join(tmp, "partial-limit.cbz")
    before = open(partial, "rb").read()
    try:
        build_cbz_summary.main(["-i", partial, "--config", cfg, "--magi-only", "--magi", partial_magi,
                                "--write-comicinfo"])
        raise AssertionError("incomplete Magiv output was accepted")
    except SystemExit as e:
        assert "does not cover every page" in str(e)
    assert open(partial, "rb").read() == before

    # Discarding one book's cache never deletes another book with the same title.
    target_work = build_cbz_summary.default_work(partial)
    other_work = os.path.join(os.path.dirname(target_work), "partial-limit-aaaaaaaaaa")
    os.makedirs(target_work, exist_ok=True)
    os.makedirs(other_work, exist_ok=True)
    build_cbz_summary.main(["-i", partial, "--discard-work"])
    assert not os.path.exists(target_work) and os.path.isdir(other_work)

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
