"""Tests for comicinfo.py: what goes into ComicInfo.xml, what is kept, and that the pages survive.

Run (offline, needs only Python 3 and Pillow):
  nix shell --impure --expr "(import <nixpkgs> {}).python3.withPackages (p: [ p.pillow ])" -c python3 -I pkgs/build-cbz-summary/comicinfo.test.py
"""
import os
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_cbz_summary  # noqa: E402
import comicinfo  # noqa: E402

FAKKU = """<?xml version='1.0' encoding='utf-8'?>
<ComicInfo>
  <Series>Sleep Sales</Series>
  <Summary>I'll ease all your bedding worries. ❤</Summary>
  <Tags>Busty, Glasses, Vanilla</Tags>
  <Notes>Tagged by update-cbz-tags</Notes>
  <Manga>YesAndRightToLeft</Manga>
</ComicInfo>"""


def summary(synopsis="A saleswoman demonstrates a sleep pillow and dozes off.", roles=True):
    # The reading pass's "role" is its latest running note; the summary's cast roles are the
    # short ones written from the whole story, and the only ones the Cast line uses.
    index = {"synopsis": synopsis}
    if roles:
        index["cast"] = [{"name": "Takashima Akane", "role": "bedding saleswoman"},
                         {"name": "KASE", "role": "customer"}]
    return {"source": "Sleep Sales.cbz", "index": index,
            "cast": {"C1": {"name": "TAKASHIMA AKANE", "role": "now awake, argued with C2", "look": "ponytail, glasses"},
                     "C2": {"name": "KASE", "role": "reluctant resident", "look": "short dark hair"},
                     "C3": {"name": None, "role": "neighbour", "look": "tall"},
                     "C4": {"name": "CHIEF", "role": "Akane's boss", "look": ""}}}


def named():
    line = lambda cid: {"speaker_id": cid, "text": "x"}
    return [{"page": "01", "panels": [{"dialogue": [line("C1"), line("C1"), line("C2"), line("C3"), line("C4")]}]}]


def fields(xml):
    return {el.tag: el.text or "" for el in ET.fromstring(xml)}


# ---------- the XML ----------
xml, changes = comicinfo.updated_xml(FAKKU.encode(), summary(), named(), "v1 2026-12-17 model=m")
f = fields(xml)
assert f["Summary"].startswith("I'll ease all your bedding worries. ❤\n\n" + comicinfo.MARKER + "\n"), f["Summary"]
assert "A saleswoman demonstrates a sleep pillow" in f["Summary"]
assert "Cast: Takashima Akane (bedding saleswoman; ponytail, glasses), Kase (customer; short dark hair)" in f["Summary"], f["Summary"]
assert f["Characters"] == "Takashima Akane, Kase", f["Characters"]  # no unnamed C3, no title-only CHIEF
assert f["MainCharacterOrTeam"] == "Takashima Akane"
assert f["Notes"] == "Tagged by update-cbz-tags\nbuild-cbz-summary: v1 2026-12-17 model=m", f["Notes"]
for tag in ("Series", "Tags", "Manga"):
    assert f[tag] == fields(FAKKU.encode())[tag], tag
assert set(changes) == {"Summary", "Characters", "MainCharacterOrTeam", "Notes"}, changes
assert "now awake" not in f["Summary"] and "reluctant" not in f["Summary"]
# Without the summary's roles (an older run), the Cast line gives looks only.
f6 = fields(comicinfo.updated_xml(FAKKU.encode(), summary(roles=False), named(), "v1")[0])
assert "Cast: Takashima Akane (ponytail, glasses), Kase (short dark hair)" in f6["Summary"], f6["Summary"]

# The same run again changes nothing; a new synopsis replaces only the generated block.
again, changes = comicinfo.updated_xml(xml, summary(), named(), "v1 2026-12-17 model=m")
assert changes == {} and again == xml, changes
newer, changes = comicinfo.updated_xml(xml, summary("A better synopsis."), named(), "v2 2026-12-18 model=m")
f2 = fields(newer)
assert f2["Summary"].count(comicinfo.MARKER) == 1 and "A better synopsis." in f2["Summary"]
assert "sleep pillow" not in f2["Summary"] and f2["Summary"].startswith("I'll ease all your bedding worries.")
assert f2["Notes"].count("build-cbz-summary:") == 1 and "v2" in f2["Notes"]

# An empty Summary gets only the block; a missing ComicInfo.xml gets created.
f3 = fields(comicinfo.updated_xml(b"<ComicInfo><Summary /></ComicInfo>", summary(), named(), "v1")[0])
assert f3["Summary"].startswith(comicinfo.MARKER), f3["Summary"]
f4 = fields(comicinfo.updated_xml(b"", summary(), named(), "v1")[0])
assert f4["Characters"] == "Takashima Akane, Kase"

# Characters set by hand (no provenance line of ours) are kept; ours are replaced on a rerun.
hand = b"<ComicInfo><Characters>Akane</Characters></ComicInfo>"
assert fields(comicinfo.updated_xml(hand, summary(), named(), "v1")[0])["Characters"] == "Akane"
ours = comicinfo.updated_xml(b"<ComicInfo><Characters>Old Name</Characters><Notes>build-cbz-summary: v0</Notes>"
                             b"</ComicInfo>", summary(), named(), "v1")[0]
assert fields(ours)["Characters"] == "Takashima Akane, Kase"

# No synopsis (the summary step failed): Summary is left alone.
f5 = fields(comicinfo.updated_xml(FAKKU.encode(), summary(""), named(), "v1")[0])
assert f5["Summary"] == "I'll ease all your bedding worries. ❤"
assert comicinfo.title_case("O'BRIEN MARY-JANE") == "O'Brien Mary-Jane"

# Completion markers preserve other fields, are case-insensitively idempotent and do not
# create a summary provenance note for the detector-only stage.
marked, changes = comicinfo.add_tags(FAKKU.encode(), ["Magiv"])
assert fields(marked)["Tags"] == "Busty, Glasses, Vanilla, Magiv"
assert fields(marked)["Notes"] == "Tagged by update-cbz-tags"
assert comicinfo.add_tags(marked, ["magiv"])[1] == {}
marked, _ = comicinfo.add_tags(marked, ["AI Summary"])
assert fields(marked)["Tags"].endswith("Magiv, AI Summary")
marked, _ = comicinfo.add_tags(marked, ["Flagged"])
assert comicinfo.add_tags(marked, ["FLAGGED"])[1] == {}
cleared, changes = comicinfo.remove_tags(marked, ["flagged"])
assert fields(cleared)["Tags"].endswith("Magiv, AI Summary") and set(changes) == {"Tags"}
assert comicinfo.remove_tags(cleared, ["Flagged"])[1] == {}

# ---------- the archive ----------
tmp = tempfile.mkdtemp(prefix="comicinfo-test-")
try:
    os.environ["XDG_CACHE_HOME"] = os.path.join(tmp, "cache")
    book = os.path.join(tmp, "Sleep Sales.cbz")
    pages = {f"p/{k:03d}.jpg": os.urandom(5000) for k in (1, 2, 3)}
    with zipfile.ZipFile(book, "w") as z:
        z.writestr("ComicInfo.xml", FAKKU, compress_type=zipfile.ZIP_DEFLATED)
        for n, data in pages.items():
            z.writestr(n, data, compress_type=zipfile.ZIP_STORED)
    work = build_cbz_summary.default_work(book)
    order = [i.filename for i in zipfile.ZipFile(book).infolist()]

    assert comicinfo.write(book, summary(), named(), "v1", dry_run=True)
    assert zipfile.ZipFile(book).read("ComicInfo.xml").decode() == FAKKU  # dry run wrote nothing

    changes = comicinfo.write(book, summary(), named(), "v1")
    assert "Characters" in changes
    with zipfile.ZipFile(book) as z:
        assert [i.filename for i in z.infolist()] == order
        assert all(z.read(n) == data for n, data in pages.items())
        assert all(z.getinfo(n).compress_type == zipfile.ZIP_STORED for n in pages)
        assert "Takashima Akane" in z.read("ComicInfo.xml").decode()
    assert build_cbz_summary.default_work(book) == work  # manga-photo and resumes still find it
    assert not [n for n in os.listdir(tmp) if "comicinfo-tmp" in n]
    assert comicinfo.write(book, summary(), named(), "v1") == {}  # nothing left to change

    bare = os.path.join(tmp, "bare.cbz")
    with zipfile.ZipFile(bare, "w") as z:
        z.writestr("001.jpg", b"page")
    comicinfo.write(bare, summary(), named(), "v1")
    with zipfile.ZipFile(bare) as z:
        assert z.read("001.jpg") == b"page" and "Kase" in z.read("ComicInfo.xml").decode()
finally:
    shutil.rmtree(tmp)
print("ok")
