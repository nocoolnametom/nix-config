"""Tests for series-cast continuity: names, head-crop matching, plot threads.

Run (offline, needs only Python 3 and Pillow):
  nix shell --impure --expr "(import <nixpkgs> {}).python3.withPackages (p: [ p.pillow ])" -c python3 -I pkgs/build-cbz-summary/series_cast.test.py
"""
import io
import json
import os
import sys
import tempfile
import zipfile

from PIL import Image, ImageDraw

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import series_cast  # noqa: E402
import screenplay  # noqa: E402


def paint(hair, skin, part="left"):
    """A standing figure: hair on top, a part, skin below. Clothes are below the head crop."""
    im = Image.new("RGB", (96, 220), skin)
    draw = ImageDraw.Draw(im)
    draw.rectangle([0, 0, 95, 78], fill=hair)
    if part == "left":
        draw.rectangle([6, 8, 16, 72], fill=skin)
    elif part == "right":
        draw.rectangle([78, 8, 90, 72], fill=skin)
    elif part == "bangs":
        draw.rectangle([18, 58, 78, 78], fill=hair)
    draw.rectangle([0, 150, 95, 219], fill=(20, 40, 180))  # clothes, outside the head crop
    return im


def sig_of(im):
    crop = series_cast.head_image(im, (0, 0, im.width - 1, im.height - 1))
    assert crop is not None
    return series_cast.signature(crop)


def test_crop_scores_separate_people():
    yukino = sig_of(paint((20, 20, 24), (240, 210, 190), "left"))
    yukino_shift = sig_of(paint((24, 22, 28), (236, 206, 186), "left"))
    other_part = sig_of(paint((20, 20, 24), (240, 210, 190), "right"))
    blonde = sig_of(paint((230, 200, 80), (240, 210, 190), "bangs"))
    same = series_cast.crop_score(yukino, yukino_shift)
    part = series_cast.crop_score(yukino, other_part)
    hair = series_cast.crop_score(yukino, blonde)
    assert same >= series_cast.MIN_CROP, same
    assert part < series_cast.MIN_CROP, part
    assert hair < series_cast.MIN_CROP, hair
    assert same >= part + series_cast.CROP_MARGIN, (same, part, hair)


def test_name_links_need_a_second_signal():
    doc = series_cast.empty("Example", "Example")
    doc["characters"] = [
        {"id": "S1", "name": "Yamada Hanako", "look": "black bob, round glasses"},
        {"id": "S2", "name": "Mori Emi", "look": "long hair"},
        {"id": "S3", "name": "Yuki", "look": "short hair"},
    ]
    # A single given name is not enough, even when it is spelled the same.
    assert series_cast.match_chapter(doc, {"C1": {"name": "Yuki", "look": "short hair"}}) == {}
    # A fragment of a longer name is not enough either (a relative can share the surname).
    assert series_cast.match_chapter(doc, {"C2": {"name": "Mori"}}) == {}
    # The full name links.
    assert series_cast.match_chapter(doc, {"C3": {"name": "Yamada Hanako", "look": "black bob, round glasses"}}) == {"C3": "S1"}
    # A given name that is also part of a longer stored name is not linked. It is reviewed.
    conflicts = []
    links = series_cast.match_chapter(
        doc, {"C4": {"name": "Hanako", "look": "black bob, round glasses"}},
        title="New Editor Yamada-san (First Day)", conflicts=conflicts)
    assert links == {} and conflicts, (links, conflicts)
    # The model saying that an unnamed person is a known one is only a suggestion.
    conflicts = []
    assert series_cast.match_chapter(doc, {"C5": {"name": None, "look": "black bob, round glasses"}},
                                     hints={"C5": "S1"}, conflicts=conflicts) == {}
    assert conflicts[0]["series_id"] == "S1" and "suggested" in conflicts[0]["reason"], conflicts
    # A swapped earlier chapter stored the editor's name on the artist. A later, correct
    # Yamada must not inherit that ID when the looks clash, and a hint must not force it.
    swapped = series_cast.empty("Sample", "Sample")
    swapped["characters"] = [{"id": "S1", "name": "Yamada Hanako", "look": "short dark hair, sharp eyes"}]
    conflicts = []
    # The chapter only prints the given name. The title supplies the surname, but the
    # looks share no fixed mark (glasses against a face described without them).
    assert series_cast.match_chapter(
        swapped, {"C1": {"name": "Hanako", "look": "short dark hair, glasses"}},
        title="New Editor Yamada-san (First Day)", conflicts=conflicts) == {}
    assert conflicts and conflicts[0]["series_id"] == "S1", conflicts
    conflicts.clear()
    assert series_cast.match_chapter(
        swapped, {"C1": {"name": "Yamada Hanako", "look": "black hair in a ponytail"}},
        hints={"C1": "S1"}, conflicts=conflicts) == {}
    assert conflicts


def test_threads_keep_early_chapters():
    doc = series_cast.empty("Example", "Example")
    intro = [{"kind": "introduced", "name": "Mio", "quote": "This is Mio."}]
    doc, links = series_cast.update(
        doc, {"C1": {"name": "Mio", "look": "black hair"}}, lines={"C1": 4},
        source="c01.cbz", plot="Mio joins the club.", evidence={"C1": intro})
    assert links["C1"] == "S1"
    doc, _ = series_cast.update(
        doc, {"C2": {"name": "Mio", "look": "black hair"}}, lines={"C2": 2},
        source="c05.cbz", links={"C2": "S1"}, plot="Mio returns for the tournament.",
        evidence={"C2": intro})
    assert len(doc["threads"]) == 1, doc["threads"]
    thread = doc["threads"][0]
    assert thread["chapters"] == ["c01.cbz", "c05.cbz"], thread
    assert "joins the club" in thread["summaries"]["c01.cbz"]
    assert "tournament" in thread["summary"]
    # A chapter about someone else is its own thread, and does not erase the first.
    doc, _ = series_cast.update(
        doc, {"C1": {"name": "Aoi", "look": "short hair"}}, lines={"C1": 6},
        source="c06.cbz", plot="Aoi starts a different contest.")
    assert len(doc["threads"]) == 2, doc["threads"]
    assert any("joins the club" in t["summaries"].get("c01.cbz", "") for t in doc["threads"])
    # Rerunning a chapter replaces its synopsis and does not double the line count.
    doc, _ = series_cast.update(
        doc, {"C1": {"name": "Mio", "look": "black hair"}}, lines={"C1": 4},
        source="c01.cbz", links={"C1": "S1"}, plot="Mio joins the club and meets the captain.",
        evidence={"C1": intro})
    yukino = next(p for p in doc["characters"] if p["id"] == "S1")
    assert yukino["lines"] == 6, yukino  # 4 from the rerun + 2 from c05, not 4+4+2
    prompt = series_cast.prior_prompt_block(doc)
    assert "Mio" in prompt and "joins the club and meets the captain" in prompt
    assert "Plot threads" in prompt


def test_title_prefix_name_tag_and_exact_series_name():
    import screenplay
    assert screenplay.name_key("Chief Editor Nao-san") == "NAO"
    assert screenplay.display_name("Chief Editor Nao-san") == "Nao"
    # An employer and a job title come off when a name follows, with or without a slash.
    assert screenplay.display_name("Tea Press / Comic Editor Nao Mori") == "Nao Mori"
    assert screenplay.display_name("Tea Press Comic Editor Nao Mori") == "Nao Mori"
    assert screenplay.name_key("Tea Press / Comic Editor Nao Mori") == "NAO MORI"
    assert screenplay.name_key("Tea Press Comic Editor Nao Mori") == "NAO MORI"
    assert screenplay.name_key("Comic Editor") == "COMIC EDITOR"
    assert screenplay.display_name("Doctor Mori") == "Doctor Mori"
    assert screenplay.display_name("Professor X") == "Professor X"
    assert screenplay.name_key("Ms. Mori") == "MS MORI"
    # A bare name that ends like an honorific is the whole name. "-san" still comes off.
    assert screenplay.display_name("Kichi") == "Kichi"
    assert screenplay.display_name("Kichi-san") == "Kichi"
    assert screenplay.display_name("Monee") == "Monee"
    assert screenplay.display_name("Monee-san") == "Monee"
    assert screenplay.display_name("Ritan") == "Ritan"
    assert screenplay.display_name("Ritan-san") == "Ritan"
    assert screenplay.reader_name("KICHI") == "Kichi"
    assert screenplay.name_key("Ms Mori") != screenplay.name_key("Captain Mori")
    assert series_cast.names_confirmed("Chief Editor Nao", "Nao", same_series=True)
    assert screenplay.name_key("Emi Mori") == "EMI MORI"
    pages = [{"page": "1", "panels": [{"description": "She wears her own tag.", "dialogue": []}],
              "name_evidence": [{"kind": "mentioned", "name": "Rin", "who": "C1", "speaker": None,
                                 "quote": "name tag says Rin"}]}]
    assigned, _ = screenplay.resolve_names(pages)
    assert assigned == {"C1": "RIN"}, assigned
    fake = [{"page": "1", "panels": [{"description": "The name tag is fake.", "dialogue": []}],
             "name_evidence": [{"kind": "mentioned", "name": "Rin", "who": "C1", "speaker": None,
                                "quote": "name tag says Rin"}]}]
    assert screenplay.resolve_names(fake)[0] == {}
    doc = series_cast.empty("Paper", "paper")
    doc["characters"] = [{"id": "S1", "name": None, "look": "short dark hair", "series": ["Paper Trail"]}]
    doc["books"] = [{"series": "Paper Trail", "linked": {"C1": "S1"},
                     "people": {"C1": {"name": "Hana"}}}]
    assert series_cast.match_chapter(
        doc, {"C2": {"name": "Hana", "look": "short dark hair"}}, series_name="Paper Trail") == {"C2": "S1"}
    assert series_cast.match_chapter(
        doc, {"C2": {"name": "Hana", "look": "short dark hair"}}, series_name="Other Story") == {}


def test_reader_name_is_what_gets_written(tmp):
    """JSON, Markdown and ComicInfo show the reader name. raw_cast keeps the full form."""
    import build_cbz_summary
    import comicinfo
    pages = [{"page": "1", "panels": [{
        "characters": ["ULTIMATE EDITOR NAO", "DOCTOR MORI"],
        "description": "ULTIMATE EDITOR NAO meets DOCTOR MORI.",
        "dialogue": [{"speaker": "ULTIMATE EDITOR NAO", "speaker_id": "C1",
                      "text": "Hello, DOCTOR MORI"}]}]}]
    full = {"C1": {"name": "ULTIMATE EDITOR NAO", "role": "editor"},
            "C2": {"name": "DOCTOR MORI", "role": "doctor"}}
    named, reader = screenplay.display_names(pages, full)
    assert reader["C1"]["name"] == "Nao" and reader["C2"]["name"] == "Doctor Mori", reader
    assert screenplay.display_name("Professor X") == "Professor X"
    assert screenplay.name_key("Doctor Mori") == "DOCTOR MORI"
    panel = named[0]["panels"][0]
    assert panel["characters"] == ["Nao", "Doctor Mori"], panel
    assert panel["dialogue"][0]["speaker"] == "Nao"
    assert panel["dialogue"][0]["text"] == "Hello, DOCTOR MORI"
    assert "Ultimate Editor" not in panel["description"] and "Doctor Mori" in panel["description"]
    summary = {"source": "paper.cbz", "cast": reader, "raw_cast": full,
               "index": {"synopsis": "Nao meets Doctor Mori."}}
    md = screenplay.markdown(named, summary)
    listed = build_cbz_summary.cast_markdown(summary, named)
    assert "Ultimate Editor" not in md and "Ultimate Editor" not in listed, (md, listed)
    assert "Nao" in md and "Doctor Mori" in listed
    xml, _changes = comicinfo.updated_xml(None, summary, named, "test")
    text = xml.decode()
    assert "Ultimate Editor" not in text and "<Characters>Nao, Doctor Mori</Characters>" in text, text
    folder = os.path.join(tmp, "book")
    os.makedirs(folder)
    cbz = os.path.join(folder, "paper.cbz")
    __import__("zipfile").ZipFile(cbz, "w").close()
    work = os.path.join(tmp, "work")
    os.makedirs(work)

    class A:
        input = cbz
        book_key = ["page-1"]
        no_magi = True
        magi = None
        no_sidecar_markdown = True

    build_cbz_summary.save_screenplay(A(), {}, work, summary, named, True)
    doc = json.load(open(os.path.join(folder, ".screenplay", "paper.json")))
    assert doc["cast"]["C1"]["name"] == "Nao" and doc["cast"]["C2"]["name"] == "Doctor Mori", doc["cast"]
    assert doc["raw_cast"]["C1"]["name"] == "ULTIMATE EDITOR NAO", doc["raw_cast"]
    assert doc["raw_cast"]["C2"]["name"] == "DOCTOR MORI"


def test_short_name_links_to_later_short_name(tmp):
    """A full name stays in review. Two later chapters that both use the short name still link."""
    folder = os.path.join(tmp, "Short")
    side = os.path.join(folder, ".screenplay")
    os.makedirs(side)
    chapters = (("c01.json", "Emi Nao"), ("c02.json", "Nao"), ("c03.json", "Nao"))
    for name, who in chapters:
        with open(os.path.join(side, name), "w") as f:
            json.dump({"source": name.replace(".json", ".cbz"),
                       "cast": {"C1": {"name": who, "look": "short dark hair"}},
                       "pages": [{"panels": [{"dialogue": [{"speaker_id": "C1", "text": "hello"}]}]}]}, f)
    doc = series_cast.rebuild_from_screenplays(folder, series_name="Short")
    books = {os.path.basename(b["source"]): b for b in doc["books"]}
    full = books["c01.cbz"]["linked"]["C1"]
    short = books["c02.cbz"]["linked"]["C1"]
    assert books["c03.cbz"]["linked"]["C1"] == short, doc
    assert full != short, doc
    assert any(c.get("chapter_id") == "C1" and "longer" in c.get("reason", "") for c in doc.get("conflicts") or []), doc


def test_rebuild_passes_the_series_name(tmp):
    """The rebuild caller, not only match_chapter, must carry a one-word name."""
    folder = os.path.join(tmp, "Paper Trail")
    side = os.path.join(folder, ".screenplay")
    os.makedirs(side)
    for name, quote in (("c01.json", "Hana waves"), ("c02.json", "Hana waves again")):
        with open(os.path.join(side, name), "w") as f:
            json.dump({"source": name.replace(".json", ".cbz"),
                       "cast": {"C1": {"name": "Hana", "look": "short dark hair"}},
                       "pages": [{"panels": [{"dialogue": [{"speaker_id": "C1", "text": quote}]}]}]}, f)
    doc = series_cast.rebuild_from_screenplays(folder, series_name="Paper Trail")
    assert any(p.get("name") == "Hana" and len(p.get("seen_in") or []) == 2 for p in doc["characters"]), doc
    # A job title is not a different name. A courtesy title is.
    titled = os.path.join(tmp, "Desk")
    side = os.path.join(titled, ".screenplay")
    os.makedirs(side)
    for name, who in (("c01.json", "Nao"), ("c02.json", "Ultimate Editor Nao")):
        with open(os.path.join(side, name), "w") as f:
            json.dump({"source": name.replace(".json", ".cbz"),
                       "cast": {"C1": {"name": who, "look": "short dark hair"}},
                       "pages": [{"panels": [{"dialogue": [{"speaker_id": "C1", "text": "hello"}]}]}]}, f)
    doc = series_cast.rebuild_from_screenplays(titled, series_name="Desk")
    assert any(p.get("name") and len(p.get("seen_in") or []) == 2 for p in doc["characters"]), doc
    assert not series_cast.names_confirmed("Ms Mori", "Captain Mori", same_series=True)
    shown = screenplay.render_summary({}, {"C1": {"name": "Ultimate Editor Nao", "role": "editor"}})
    assert "Ultimate Editor" not in shown and "Nao" in shown, shown
    # A shorter piece of a longer name is not linked; it is left for review.
    doc["characters"][0]["name"] = "Emi Nao"
    conflicts = []
    assert series_cast.match_chapter(
        doc, {"C1": {"name": "Nao", "look": "short dark hair"}}, series_name="Paper Trail",
        conflicts=conflicts) == {}
    assert conflicts and "longer" in conflicts[0]["reason"]


def test_offscreen_mention_is_not_assigned():
    import screenplay
    drawn = [{"page": "1", "panels": [{"characters": ["C1", "C2"], "dialogue": [
        {"speaker": "UNKNOWN", "speaker_id": None, "text": "Rin would get on with Ken"},
        {"speaker": "UNKNOWN", "speaker_id": None, "text": "Ken has not met Rin"}]}],
        "name_evidence": [
            {"kind": "mentioned", "name": "Rin", "who": None, "speaker": None, "quote": "Rin would get on with Ken"},
            {"kind": "mentioned", "name": "Ken", "who": None, "speaker": None, "quote": "Ken has not met Rin"},
            {"kind": "mentioned", "name": "Rin", "who": None, "speaker": None, "quote": "Ken has not met Rin"}]}]
    assigned, report = screenplay.resolve_names(drawn)
    assert assigned == {}, assigned
    assert all(row.get("id") != "C1" for row in report["suggestions"])
    # The people discussed are not the people drawn. Still no assignment.
    other = [{"page": "1", "panels": [{"characters": ["C1"], "dialogue": [
        {"speaker": "C1", "speaker_id": "C1", "text": "Rin is late"},
        {"speaker": "C1", "speaker_id": "C1", "text": "Rin said so"}]}],
        "name_evidence": [
            {"kind": "mentioned", "name": "Rin", "who": None, "speaker": "C1", "quote": "Rin is late"},
            {"kind": "mentioned", "name": "Rin", "who": None, "speaker": "C1", "quote": "Rin said so"}]}]
    assigned, report = screenplay.resolve_names(other)
    assert "C1" not in assigned, assigned
    assert all(row.get("id") != "C1" for row in report["suggestions"])
    # Two unnamed speakers: a mentioned name is not suggested for every one of them.
    crowd = [{"page": "1", "panels": [{"characters": ["C1", "C2"], "dialogue": [
        {"speaker": "C1", "speaker_id": "C1", "text": "hello"},
        {"speaker": "C2", "speaker_id": "C2", "text": "hello"}]}],
        "name_evidence": [
            {"kind": "mentioned", "name": "Rin", "who": None, "speaker": None, "quote": "Rin is late"},
            {"kind": "mentioned", "name": "Rin", "who": None, "speaker": None, "quote": "Rin said so"}]}]
    assert screenplay.resolve_names(crowd)[1]["suggestions"] == []
    one = [{"page": "1", "panels": [{"characters": ["C1", "C2"], "dialogue": [
        {"speaker": "C1", "speaker_id": "C1", "text": "Rin is late"},
        {"speaker": "C2", "speaker_id": "C2", "text": "I heard"}]}],
        "name_evidence": [
            {"kind": "mentioned", "name": "Rin", "who": None, "speaker": "C1", "quote": "Rin is late"},
            {"kind": "mentioned", "name": "Rin", "who": None, "speaker": "C1", "quote": "Rin said so"}]}]
    suggested = screenplay.resolve_names(one)[1]["suggestions"]
    assert suggested == [{"id": "C2", "name": "RIN", "reason": "mentioned, not tied to an ID"}], suggested
    # One stray line is not a block. The same clash twice is.
    once = screenplay.review_ids(
        [{"name_evidence": [
            {"kind": "addressed", "name": "Hana", "who": "C1", "speaker": "C2"},
            {"kind": "addressed", "name": "Ken", "who": "C1", "speaker": "C2"},
            {"kind": "mentioned", "name": "Hana", "who": None, "speaker": "C2", "quote": "the look on Hana's face"}]}],
        {"C2": "HANA"})
    assert once == {}, once
    blocked = screenplay.review_ids(
        [{"name_evidence": [
            {"kind": "addressed", "name": "Hana", "who": "C1", "speaker": "C2"},
            {"kind": "addressed", "name": "Hana", "who": "C1", "speaker": "C2"},
            {"kind": "addressed", "name": "Ken", "who": "C1", "speaker": "C2"},
            {"kind": "addressed", "name": "Ken", "who": "C1", "speaker": "C2"},
            {"kind": "mentioned", "name": "Hana", "who": None, "speaker": "C2", "quote": "the look on Hana's face"},
            {"kind": "mentioned", "name": "Hana", "who": None, "speaker": "C2", "quote": "Hana would not"}]}],
        {"C2": "HANA"})
    assert set(blocked) == {"C1", "C2"}, blocked
    # Two misread self-mentions do not outweigh several lines addressed to that person.
    outweighed = screenplay.review_ids(
        [{"name_evidence": [
            {"kind": "addressed", "name": "Hana", "who": "C1"},
            {"kind": "addressed", "name": "Hana", "who": "C1"},
            {"kind": "addressed", "name": "Hana", "who": "C1"},
            {"kind": "addressed", "name": "Hana", "who": "C1"},
            {"kind": "addressed", "name": "Hana", "who": "C1"},
            {"kind": "mentioned", "name": "Hana", "who": None, "speaker": "C1", "quote": "Listen, Hana."},
            {"kind": "mentioned", "name": "Hana", "who": None, "speaker": "C1", "quote": "a roof with Hana"}]}],
        {"C1": "HANA"})
    assert outweighed == {}, outweighed
    # A near spelling and a title are not a second name.
    assert screenplay._close_spelling("KIRI", "KIRRI")
    assert screenplay.review_ids(
        [{"name_evidence": [
            {"kind": "addressed", "name": "Kiri", "who": "C1"},
            {"kind": "addressed", "name": "Kirri", "who": "C1"},
            {"kind": "addressed", "name": "Kiri", "who": "C1"},
            {"kind": "addressed", "name": "Kirri", "who": "C1"},
            {"kind": "addressed", "name": "Sensei", "who": "C1"}]}],
        {}) == {}


def saved(folder, n, name, look, author="", flagged=False, cid="C1"):
    side = os.path.join(folder, ".screenplay")
    os.makedirs(side, exist_ok=True)
    person = {"name": name, "look": look}
    doc = {"source": f"c{n:02d}.cbz", "author": author, "cast": {cid: person}, "raw_cast": {cid: dict(person)},
           "content_check": {"flagged": flagged},
           "pages": [{"page": "1", "panels": [{"characters": [name or cid], "dialogue": [
               {"speaker_id": cid, "speaker": name or cid, "text": "Tea?"}]}]}]}
    with open(os.path.join(side, f"c{n:02d}.json"), "w") as f:
        json.dump(doc, f)


def linked(doc):
    """{source: {chapter ID: series ID}}"""
    return {b["source"]: b["linked"] for b in doc["books"]}


def test_one_directory_links():
    import screenplay
    tmp = tempfile.mkdtemp()
    look = "short dark hair"
    # Full name, then the short name twice: the full one is left for review, the others link.
    d = os.path.join(tmp, "Tea Shop")
    for n, name in ((1, "Yamada Hana"), (2, "Hana"), (10, "Hana")):
        saved(d, n, name, look)
    got = linked(series_cast.rebuild_from_screenplays(d))
    assert list(got) == ["c01.cbz", "c02.cbz", "c10.cbz"], got
    assert got["c02.cbz"]["C1"] == got["c10.cbz"]["C1"] != got["c01.cbz"]["C1"], got
    # An anthology: another author's Hana is someone else, and that is recorded. The first
    # author's next story still finds the right one. A full name may cross authors.
    d = os.path.join(tmp, "Anthology")
    for n, name, author in ((1, "Hana", "a"), (2, "Hana", "b"), (3, "Hana", "a"), (4, "Mori Emi", "a"),
                            (5, "Mori Emi", "b")):
        saved(d, n, name, look, author=author)
    doc = series_cast.rebuild_from_screenplays(d)
    got = {k: v["C1"] for k, v in linked(doc).items()}
    assert got["c01.cbz"] == got["c03.cbz"] != got["c02.cbz"], got
    assert got["c04.cbz"] == got["c05.cbz"], got
    assert [c["source"] for c in doc["conflicts"] if "another author" in c["reason"]] == ["c02.cbz"], doc["conflicts"]
    # A new hairstyle is the same person; a man and a woman, or other hair colors, are not.
    for a, b, same in (("long dark hair, side ponytail", "long dark hair in a bun", True),
                       ("tall man, short dark hair", "woman, short dark hair", False),
                       ("short black hair", "long blonde hair", False)):
        d = tempfile.mkdtemp(dir=tmp)
        saved(d, 1, "Yuki", a)
        saved(d, 2, "Yuki", b)
        doc = series_cast.rebuild_from_screenplays(d)
        got = linked(doc)
        assert (got["c01.cbz"]["C1"] == got["c02.cbz"]["C1"]) is same, (a, b, got)
        assert same or doc["conflicts"], (a, b)
    # A flagged chapter stays out.
    d = tempfile.mkdtemp(dir=tmp)
    saved(d, 1, "Yuki", look, flagged=True)
    saved(d, 2, "Yuki", look)
    assert list(linked(series_cast.rebuild_from_screenplays(d, accept=series_cast.not_flagged))) == ["c02.cbz"]
    # Absorbing twice adds nothing, and a name a chapter already has is kept.
    d = os.path.join(tmp, "Twice")
    saved(d, 1, "Chief Editor Nao", look)
    saved(d, 2, "Nao", look)
    doc, n = series_cast.absorb_saved(series_cast.empty("Twice", "Twice"), d, "Twice", write_back=True)
    assert n == 2 and series_cast.absorb_saved(doc, d, "Twice")[1] == 0
    with open(os.path.join(d, ".screenplay", "c01.json")) as f:
        first = json.load(f)
    assert first["raw_cast"]["C1"]["name"] == "Chief Editor Nao" and first["raw_cast"]["C1"]["series_id"] == "S1"
    with open(os.path.join(d, ".series-cast", "pending-uploads.txt")) as f:
        assert f.read().split() == [".screenplay/c01.json", ".screenplay/c02.json"]
    # Names: only a marked-off honorific comes off, and an honorific alone names nobody.
    for raw, key in (("Kichi", "KICHI"), ("Kichi-san", "KICHI"), ("HANAKO- NEE'S", "HANAKO"), ("Sensei", ""),
                     ("HANA-CHAN", "HANA"), ("Hana san", "HANA")):
        assert screenplay.name_key(raw) == key, (raw, screenplay.name_key(raw))
    assert not screenplay._close_spelling("MIO", "RIO") and screenplay._close_spelling("AYAHIKO", "AYAIKO")
    # Two misread lines do not outweigh two that name the person; more of them do.
    def row(kind, who, speaker):
        return {"kind": kind, "name": "Hana", "who": who, "speaker": speaker, "quote": "Hana..."}
    for third, blocked in ((2, False), (3, True)):
        rows = [row("addressed", "C1", "C2")] * 2 + [row("mentioned", None, "C1")] * third
        assert ("C1" in screenplay.review_ids([{"name_evidence": rows}], {"C1": "HANA"})) is blocked, third
    __import__("shutil").rmtree(tmp)


def test_synopsis_name_is_case_sensitive():
    import screenplay
    assert screenplay.align_synopsis({}, {"C1": {"role": "idol"}}, "The idol who has a manager.")[0] == {}
    assert screenplay.align_synopsis({}, {"C1": {"role": "teacher"}}, "The teacher asks him to stay.")[0] == {}
    got, notes = screenplay.align_synopsis({}, {"C1": {"role": "editor"}}, "The editor Endo arrives.")
    assert got == {"C1": "ENDO"} and notes[0]["applied"], (got, notes)
    assert screenplay._CARD.search("editor / the name") is None
    assert screenplay._CARD.search("Editor / Yamada Hanako").group(1) == "Yamada Hanako"
    assert screenplay._ROLE_NAME.search("the editor asks") is None


def test_series_line_only_with_references():
    import screenplay
    plain = screenplay.window_messages({}, "", None, [{"label": "001", "b64": "x"}], compact=True)
    assert "=SERIES" not in plain[1]["content"][0]["text"]
    seeded = screenplay.window_messages({}, "", None, [{"label": "001", "b64": "x"}], compact=True,
                                        prior_cast_block="People known: S1 Mio")
    assert "=SERIES" in seeded[1]["content"][0]["text"]


def test_card_lock_synopsis_plot_and_crop():
    import screenplay
    pages = [{"page": "1", "name_evidence": [
        {"kind": "name_card", "name": "Yamada Hanako", "who": "C1", "speaker": None, "quote": "card"},
        {"kind": "addressed", "name": "Tanaka", "who": "C1", "speaker": "C3", "quote": "tanaka-san"},
        {"kind": "addressed", "name": "Yamada", "who": "C3", "speaker": "C1", "quote": "yamada-san"},
    ], "panels": []}]
    assigned, report = screenplay.resolve_names(pages)
    assert assigned["C1"] == "YAMADA HANAKO", assigned
    assert assigned.get("C3") != "YAMADA HANAKO"
    assert "TANAKA" in report["aliases"].get("C1", [])
    cast = {"C3": {"role": "veteran manga artist"}, "C1": {"role": "newbie editor", "name": "Yamada Hanako"}}
    aligned, notes = screenplay.align_synopsis(
        assigned, cast, "The veteran artist Suzuki is behind. Newbie editor Yamada visits him.")
    assert aligned["C3"] == "SUZUKI", (aligned, notes)
    doc = series_cast.empty("Western", "western")
    doc, _ = series_cast.update(doc, {"C1": {"name": "Hero", "look": "cape"}}, source="a.cbz",
                                plot="A recap of another story.", carry_plot=False)
    assert doc["threads"] == []
    assert series_cast.is_manga({"Manga": "YesAndRightToLeft"})
    assert not series_cast.is_manga({"Writer": "Author Example"})
    people = [{"id": "S1", "name": "Yamada Hanako"}, {"id": "S2", "name": "Endo"}]
    assert [p["id"] for p in series_cast.comparison_candidates(
        "Hanako", "New Editor Yamada-san", people)] == ["S1"]
    assert series_cast.comparison_candidates(None, "", people) == []


def test_rerun_drops_a_swapped_name():
    """A corrected reread must not leave the wrong name on the artist's ID."""
    doc = series_cast.empty("Sample", "sample")
    addressed = [{"kind": "addressed", "name": "Yamada", "quote": "Yamada-san"}]
    doc, links = series_cast.update(
        doc, {"C3": {"name": "Yamada", "look": "short dark hair"}},
        lines={"C3": 4}, source="c05.cbz", evidence={"C3": addressed})
    assert links["C3"] == "S1"
    assert next(p for p in doc["characters"] if p["id"] == "S1").get("name") is None
    card = [{"kind": "name_card", "name": "Suzuki", "quote": "Suzuki"}]
    doc, links = series_cast.update(
        doc, {"C3": {"name": "Suzuki", "look": "short dark hair"}},
        lines={"C3": 4}, source="c05.cbz", links={"C3": "S1"}, evidence={"C3": card})
    person = next(p for p in doc["characters"] if p["id"] == "S1")
    assert person["name"] == "Suzuki", person
    assert person["lines"] == 4


def test_chapter_crops_and_prompt_images(tmp):
    im = paint((20, 20, 24), (240, 210, 190), "left")
    buf = io.BytesIO()
    im.save(buf, "PNG")
    cbz = os.path.join(tmp, "c01.cbz")
    with zipfile.ZipFile(cbz, "w") as z:
        z.writestr("001.png", buf.getvalue())
    magi = {"001": {"detections": {"characters": [[4, 4, 90, 200]], "character_cluster_labels": [0]}}}
    pages = [{"page": "001", "people": {"A": "C1"}, "panels": []}]
    crops = series_cast.chapter_crops(cbz, magi, pages)
    assert list(crops) == ["C1"] and crops["C1"]
    sigs = {"C1": [series_cast.signature(crops["C1"][0])]}
    record = series_cast.write_chapter_record(tmp, crops, {}, sigs)
    assert os.path.isfile(os.path.join(tmp, record["crops"]["C1"][0]))
    doc = series_cast.empty("Example", "Example")
    doc, links = series_cast.update(
        doc, {"C1": {"name": "Mio", "look": "black hair tied to one side"}},
        lines={"C1": 3}, source="c01.cbz", plot="Mio appears.",
        crop_sigs=sigs, crop_files=record["crops"] and {"C1": [os.path.join(tmp, record["crops"]["C1"][0])]},
        crop_dir=os.path.join(tmp, ".series-cast"))
    series_cast.save(os.path.join(tmp, ".series-cast", "Example.json"), doc)
    loaded = series_cast.load(os.path.join(tmp, ".series-cast", "Example.json"))
    assert loaded["characters"][0]["crops"], loaded
    images = series_cast.reference_images(loaded, os.path.join(tmp, ".series-cast"))
    assert images and images[0]["id"] == "S1" and images[0]["b64"]
    block = series_cast.prior_prompt_block(loaded, with_images=True)
    assert "REFERENCE" not in block or "not a page" in block or "Reference images are not pages" in block
    msgs = screenplay.window_messages({}, "", None, [{"label": "001", "b64": "xx"}],
                                      prior_cast_block=block, prior_images=images)
    text = msgs[1]["content"][0]["text"]
    assert "labels in order: 001" in text
    assert any(part.get("type") == "image_url" and "REFERENCE IMAGE" in msgs[1]["content"][i - 1]["text"]
               for i, part in enumerate(msgs[1]["content"]) if isinstance(part, dict))


def test_backfill_names_an_earlier_chapter(tmp):
    folder = os.path.join(tmp, "series")
    os.makedirs(os.path.join(folder, ".screenplay"))
    earlier = {
        "cast": {"C2": {"series_id": "S1", "look": "black hair"}},
        "raw_cast": {"C2": {"series_id": "S1", "look": "black hair"}},
        "pages": [{"panels": [{"characters": ["C2 (black hair)"],
                               "dialogue": [{"speaker": "C2 (black hair)", "speaker_id": "C2", "text": "hi"}]}]}],
        "index": {"synopsis": "Someone arrives."},
    }
    path = os.path.join(folder, ".screenplay", "c01.json")
    with open(path, "w") as f:
        json.dump(earlier, f)
    open(os.path.splitext(path)[0] + ".md", "w").write("old")
    doc = series_cast.empty("Example", "Example")
    doc["characters"] = [{"id": "S1", "name": "Mio"}]
    assert series_cast.backfill_saved(folder, doc) == 1
    saved = json.load(open(path))
    assert saved["cast"]["C2"]["name"] == "Mio"
    assert saved["pages"][0]["panels"][0]["dialogue"][0]["speaker"] == "Mio"
    assert "Mio" in open(os.path.splitext(path)[0] + ".md").read()


def test_registry_path_from_comicinfo(tmp):
    import build_cbz_summary
    cbz = os.path.join(tmp, "Book c02.cbz")
    with zipfile.ZipFile(cbz, "w") as z:
        z.writestr("ComicInfo.xml", "<ComicInfo><Series>Example Series</Series></ComicInfo>")
        z.writestr("001.png", b"x")

    class A:
        input = cbz
        url = None
        model = None
        series_cast = True
        summary_only = False
        thinking = None
        format = "compact"
        pages_per_call = 2
        timeout = 1
        key_file = None
        no_merge = False
        save_raw = False
        save_marked = False
        no_summary = False
        limit = None

    a = A()
    path, key, display = build_cbz_summary.series_registry(a)
    # The registry belongs to the directory, whatever ComicInfo says.
    assert (key, display) == series_cast.folder_key(cbz) and display == os.path.basename(os.path.dirname(cbz))
    assert series_cast.author_key({"Writer": "Author, Example"}) == series_cast.author_key({"Writer": "Example Author"})
    assert series_cast.author_key({"Writer": "A B & C D"}) == series_cast.author_key({"Writer": "C D and A B"})
    assert path.endswith(f".series-cast/{key}.json")
    argv = build_cbz_summary.screenplay_argv(a, {"llm": {"url": "http://x", "model": "m"}}, tmp, None)
    assert "--prior-cast" not in argv
    series_cast.save(path, series_cast.empty(display, key))
    argv = build_cbz_summary.screenplay_argv(a, {"llm": {"url": "http://x", "model": "m"}}, tmp, None)
    assert argv[argv.index("--prior-cast") + 1] == path


def main():
    test_crop_scores_separate_people()
    test_name_links_need_a_second_signal()
    test_title_prefix_name_tag_and_exact_series_name()
    test_offscreen_mention_is_not_assigned()
    test_one_directory_links()
    test_synopsis_name_is_case_sensitive()
    test_series_line_only_with_references()
    test_card_lock_synopsis_plot_and_crop()
    test_threads_keep_early_chapters()
    test_rerun_drops_a_swapped_name()
    tmp = tempfile.mkdtemp(prefix="series-cast-test-")
    try:
        test_rebuild_passes_the_series_name(tmp)
        test_short_name_links_to_later_short_name(tmp)
        test_reader_name_is_what_gets_written(tmp)
        test_chapter_crops_and_prompt_images(tmp)
        test_backfill_names_an_earlier_chapter(tmp)
        test_registry_path_from_comicinfo(tmp)
    finally:
        import shutil
        shutil.rmtree(tmp)
    print("ok")


if __name__ == "__main__":
    main()
