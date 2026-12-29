"""Tests for normalize_cbz_tags.py: rejoining, holding, repairing and writing, on books made
in a temporary folder. Offline; needs Pillow (screenplay.py, which comicinfo.py uses, imports it).

Run:
  nix shell --impure --expr 'with import <nixpkgs> {}; python3.withPackages (p: [ p.pillow ])' \\
    -c python3 -I pkgs/normalize-cbz-tags/normalize_cbz_tags.test.py
It is also run when the package is built.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "build-cbz-summary")]
import comicinfo  # noqa: E402
import normalize_cbz_tags as nct  # noqa: E402

VOCAB = {"version": 3,
         "tags": {"Tea": {"suggest": False},
                  "Green Tea": {"suggest": False, "implies": ["Tea"], "aliases": ["Matcha"]},
                  "X-Ray": {"suggest": False}, "Very Long Walk": {"suggest": False}},
         "remove": ["Shop Tier"], "remove_from_tags_only": ["Manga", "Old Kind"], "pending_removal": {"Big Sale": "shop"}}
URL = "https://example.org/wrong-book"
RULES = {"hold": {"tags": ["^secret"], "text": [r"\bsecret\b"], "ignore_text": ["open secret"]},
         "move": {"Shop Tier": {"field": "SeriesGroup", "values": ["Shop", "Shop Tier"]},
                  "Old Kind": {"field": "Genre", "values": ["Kind"]}},
         "batches": [{"when": {"Genre": "Import", "LanguageISO": "xx"},
                      "set": {"Genre": "Novel", "LanguageISO": "en"}, "creator_prefix": "- "}],
         "wrong": [{"web": URL, "summary": "Wrong Book, by Nobody.", "tags": ["Tea", "X-Ray"], "credit": "Nobody"}]}


def book(folder, name, **fields):
    os.makedirs(os.path.join(folder, name), exist_ok=True)
    path = os.path.join(folder, name, name + ".cbz")
    xml = "<ComicInfo>" + "".join(f"<{k}>{v}</{k}>" for k, v in fields.items()) + "</ComicInfo>"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("002.jpg", b"two")
        zf.writestr("001.jpg", b"one" * 500, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("ComicInfo.xml", xml)
        zf.writestr("extra.txt", b"kept")
    return path


def fields(path):
    return {el.tag: el.text or "" for el in ET.fromstring(comicinfo.read(path))}


def others(path):
    with zipfile.ZipFile(path) as zf:
        return [(i.filename, i.file_size, i.CRC, i.compress_type) for i in zf.infolist()
                if i.filename != "ComicInfo.xml"]


def run(*args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            code = nct.main(list(args))
        except SystemExit as e:
            code = e.code
    return code, out.getvalue()


with tempfile.TemporaryDirectory() as tmp:
    def data(name, value):
        path = os.path.join(tmp, name)
        with open(path, "w") as f:
            json.dump(value, f)
        return path

    vocab, rules = data("v.json", VOCAB), data("r.json", RULES)
    base = ("--vocabulary", vocab, "--rules", rules)
    phrases = nct.load_vocabulary(vocab)["phrases"]

    # bullets, split phrases (longest first), newlines; whole values are never pieces
    assert nct.tag_values("- Green Tea, - x-ray", phrases) == ["Green Tea", "x-ray"]
    assert nct.tag_values("Green, Tea,Very, Long, Walk\nTea", phrases) == ["Green Tea", "Very Long Walk", "Tea"]
    assert nct.tag_values("Shop, Tier, Big, Sale", phrases) == ["Shop Tier", "Big Sale"]
    assert nct.tag_values("Long, Walk, Green", phrases) == ["Long", "Walk", "Green"]

    lib = os.path.join(tmp, "lib")
    split = book(lib, "Split", Tags="Green, Tea, x-ray, Shop, Tier, Manga, Big, Sale, Novel Thing", Genre="Manga",
                 SeriesGroup="Shop", Summary="Text.", Notes="other-tool: 1")
    good = book(lib, "Good", Tags="Green Tea,Tea", Genre="Manga")
    tagged = book(lib, "Tagged", Tags="matcha, Secret Garden")
    texted = book(lib, "Texted", Tags="matcha", Summary="A secret.")
    ignored = book(lib, "Ignored", Tags="matcha", Summary="An open secret.")
    foldered = book(lib, "Secret", Tags="matcha", Series="Plain")
    copied = book(lib, "Copied", Tags="Tea, X-Ray", Web=URL, Summary="Wrong Book, by Nobody.", Writer="Nobody",
                  Penciller="Nobody", Inker="Somebody")
    own = book(lib, "Own", Tags="matcha", Web=URL, Summary="Its own words.", Writer="Somebody")
    fixed = book(lib, "Fixed", Tags="Tea, X-Ray", Web=URL, Summary="Wrong Book, by Nobody.", Writer="Nobody")
    late = book(lib, "Late", Tags="Tea, X-Ray", Web=URL, Summary="Wrong Book, by Nobody.", Writer="Nobody")
    batch = book(lib, "Batch", Tags="Tea, Old Kind", Genre="Import", LanguageISO="xx", Writer="- A Writer",
                 Inker="B - C", AgeRating="Any")
    partly = book(lib, "Partly", Tags="Tea", Genre="Import", LanguageISO="en", Writer="- A Writer")
    batch_held = book(lib, "BatchHeld", Tags="secret", Genre="Import", LanguageISO="xx", Writer="- A Writer")
    with zipfile.ZipFile(os.path.join(lib, "bare.cbz"), "w") as zf:
        zf.writestr("1.jpg", b"1")
    everything = [split, good, tagged, texted, ignored, foldered, copied, own, fixed, late, batch, partly, batch_held]
    fixes = data("f.json", {
        "Fixed/Fixed.cbz": {"Web": "https://example.org/right", "Summary": "Right.", "Writer": "Right One",
                            "Tags": ["Matcha", "Shop Tier"]},
        "Late/Late.cbz": {"Web": "https://example.org/late", "Summary": "It was secret.", "Tags": ["Tea"]},
        "Good/Good.cbz": {"Web": "https://example.org/never"}})

    # a dry run writes nothing
    before = {p: open(p, "rb").read() for p in everything}
    report = os.path.join(tmp, "dry.jsonl")
    code, out = run(*base, "--fixes", fixes, "--report", report, lib)
    assert code == 0 and "dry run" in out, out
    assert all(open(p, "rb").read() == b for p, b in before.items())
    lines = {os.path.basename(x["path"]): x for x in map(json.loads, open(report))}
    assert {k for k, v in lines.items() if v["status"] == "held"} == \
        {"Tagged.cbz", "Texted.cbz", "Secret.cbz", "Late.cbz", "BatchHeld.cbz"}, lines
    assert "Good.cbz" not in lines
    assert "big sale 1" in out and "novel thing 1" in out, out

    # --write refuses to run without a report, or over an old one
    assert run(*base, "--write", lib)[0] == 2
    assert run(*base, "--write", "--report", report, lib)[0] == 2
    assert all(open(p, "rb").read() == b for p, b in before.items())

    pages = {p: others(p) for p in everything}
    log = os.path.join(tmp, "write.jsonl")
    code, out = run(*base, "--fixes", fixes, "--report", log, "--write", lib)
    assert code == 0, out
    assert all(others(p) == pages[p] for p in everything)
    for p in (good, tagged, texted, foldered, late, partly, batch_held):
        assert open(p, "rb").read() == before[p], p
    f = fields(split)
    assert f["Tags"] == "Green Tea, X-Ray, Big Sale, Novel Thing, Tea", f
    assert (f["Genre"], f["SeriesGroup"], f["Summary"]) == ("Manga", "Shop, Shop Tier", "Text."), f
    assert f["Notes"].splitlines()[0] == "other-tool: 1" and f["Notes"].count(nct.NOTE_PREFIX) == 1, f
    assert fields(ignored)["Tags"] == "Green Tea, Tea"
    f = fields(copied)
    assert [f[k] for k in ("Web", "Summary", "Tags", "Writer", "Penciller", "Inker")] == ["", "", "", "", "", "Somebody"], f
    f = fields(own)
    assert (f["Web"], f["Summary"], f["Tags"], f["Writer"]) == ("", "Its own words.", "Green Tea, Tea", "Somebody"), f
    f = fields(fixed)
    assert (f["Web"], f["Summary"], f["Writer"]) == ("https://example.org/right", "Right.", "Right One"), f
    assert (f["Tags"], f["SeriesGroup"]) == ("Green Tea, Tea", "Shop, Shop Tier"), f
    f = fields(batch)
    assert [f[k] for k in ("Genre", "LanguageISO", "Writer", "Inker", "AgeRating", "Tags")] == \
        ["Novel, Kind", "en", "A Writer", "B - C", "Any", "Tea"], f
    saved = {x["path"]: x["old_xml"] for x in map(json.loads, open(log)) if x["status"] == "changed"}
    assert "Green, Tea, x-ray" in saved[split]
    assert not [n for _, _, names in os.walk(lib) for n in names if "tmp" in n]

    # a second run finds nothing to do
    code, out = run(*base, "--fixes", fixes, lib)
    assert code == 0 and " changed" not in out, out

    # a title may start with dots; hidden folders (a sync tool's old versions) are skipped
    dots = os.path.join(tmp, "dots")
    want = [book(dots, "...Really"), book(dots, "Plain")]
    book(os.path.join(dots, ".versions"), "Old")
    assert sorted(nct.books([dots])) == sorted(want), list(nct.books([dots]))

    # fill data goes only into empty fields, through the vocabulary, and is screened
    flib = os.path.join(tmp, "fill")
    empty = book(flib, "Empty", Web="", Writer="  ", Genre="Manga")
    full = book(flib, "Full", Web="https://example.org/mine", Summary="Mine.", Writer="Me", Tags="Tea")
    half = book(flib, "Half", Summary="Mine.", Tags="")
    risky = book(flib, "Risky", Tags="Tea")
    new = {"Web": "https://example.org/found", "Summary": "Found.", "Writer": "Them", "Tags": ["Green", "Tea"]}
    fill = data("fill.json", {"Empty/Empty.cbz": new, "Full/Full.cbz": new, "Half/Half.cbz": new,
                              "Risky/Risky.cbz": {**new, "Summary": "A secret."}})
    held_before = open(risky, "rb").read()
    code, out = run(*base, "--fill", fill, "--report", os.path.join(tmp, "fill.jsonl"), "--write", flib)
    assert code == 0 and "2 empty fields filled" in out and "1 same" in out and "1 held" in out, out
    f = fields(empty)
    assert [f[k] for k in ("Web", "Summary", "Writer", "Tags", "Genre")] == \
        ["https://example.org/found", "Found.", "Them", "Green Tea, Tea", "Manga"], f
    f = fields(full)
    assert [f[k] for k in ("Web", "Summary", "Writer", "Tags")] == ["https://example.org/mine", "Mine.", "Me", "Tea"], f
    f = fields(half)
    assert [f[k] for k in ("Web", "Summary", "Writer", "Tags")] == \
        ["https://example.org/found", "Mine.", "Them", "Green Tea, Tea"], f
    assert open(risky, "rb").read() == held_before
    assert run(*base, "--fill", data("badfill.json", {"Empty/Empty.cbz": {"Title": "No"}}), flib)[0] == 1

    # rules must say what to hold
    assert run("--vocabulary", vocab, "--rules", data("bad.json", {}), lib)[0] == 2

    # Tag-only cleanup applies aliases without the normalizer's other repairs or implications.
    tlib = os.path.join(tmp, "tag-only")
    tag_only = book(tlib, "TagOnly", Tags="- matcha, Green Tea, Shop Tier, Plain Unknown, - plain unknown",
                    Writer="- Example Author", Web=URL, Summary="Wrong Book, by Nobody.",
                    Genre="Import", LanguageISO="xx", Notes="Keep this note")
    tag_held = book(tlib, "TagHeld", Tags="- matcha, Secret Garden", Writer="- Example Author")
    tag_before, held_before = fields(tag_only), open(tag_held, "rb").read()
    tag_pages = others(tag_only)
    dry = os.path.join(tmp, "tag-only-dry.jsonl")
    code, out = run(*base, "--tag-only", "--report", dry, tlib)
    assert code == 0, out
    assert fields(tag_only) == tag_before
    result = {x["path"]: x for x in map(json.loads, open(dry))}
    assert result[tag_only]["changes"] == {
        "Tags": ["- matcha, Green Tea, Shop Tier, Plain Unknown, - plain unknown",
                 "Green Tea, Shop Tier, Plain Unknown"]}
    assert result[tag_held]["status"] == "held"
    written = os.path.join(tmp, "tag-only-write.jsonl")
    code, out = run(*base, "--tag-only", "--report", written, "--write", tlib)
    assert code == 0, out
    after = fields(tag_only)
    assert after.pop("Tags") == "Green Tea, Shop Tier, Plain Unknown"
    assert after == {k: v for k, v in tag_before.items() if k != "Tags"}
    assert others(tag_only) == tag_pages
    assert open(tag_held, "rb").read() == held_before
    assert {x["path"]: x for x in map(json.loads, open(written))}[tag_only]["old_xml"]
    assert " changed" not in run(*base, "--tag-only", tlib)[1]
    assert run(*base, "--tag-only", "--fixes", fixes, tlib)[0] == 2
    result, _ = nct.plan_tag_only(b"<ComicInfo><Tags>- matcha, Tea, Tea</Tags></ComicInfo>",
                                  nct.load_vocabulary(vocab), nct.load_rules(rules), "")
    assert result["changes"]["Tags"][1] == "Green Tea, Tea, Tea"
    invalid = os.path.join(tmp, "nested.cbz")
    with zipfile.ZipFile(invalid, "w") as archive:
        archive.writestr("ComicInfo.xml", "<ComicInfo><Tags><Name>matcha</Name></Tags></ComicInfo>")
    code, out = run(*base, "--tag-only", invalid)
    assert code == 1 and "single plain-text element" in out

print("ok")
