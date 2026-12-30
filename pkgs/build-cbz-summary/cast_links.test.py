"""Test of the second pass (cast_links.py) with invented chapters and a fake model.

Offline. Run: python3 -I pkgs/build-cbz-summary/cast_links.test.py  (needs Pillow)
"""
import json
import os
import re
import sys
import tempfile
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from PIL import Image, ImageDraw  # noqa: E402

import cast_links  # noqa: E402
import series_cast  # noqa: E402
import sidecar  # noqa: E402

LOOK = "short dark hair, glasses"


def chapter(folder, n, people, lines, evidence=(), author="a", flagged=False):
    """people: {ID: (name, look)}; lines: [(speaker ID or None, text)]; evidence: [(kind, name, who, by)]"""
    cast = {cid: {"name": name, "look": look, "role": "clerk"} for cid, (name, look) in people.items()}
    label = {cid: name or f"{cid} (unnamed)" for cid, (name, _) in people.items()}
    doc = {"source": f"c{n:02d}.cbz", "author": author, "cast": cast, "raw_cast": cast,
           "content_check": {"flagged": flagged}, "index": {"synopsis": "Tea is made."},
           "pages": [{"page": "1", "name_evidence": [
               {"kind": k, "name": name, "who": who, "speaker": by, "quote": name} for k, name, who, by in evidence],
               "panels": [{"characters": list(label.values()), "character_ids": list(people), "dialogue": [
                   {"speaker_id": cid, "speaker": label.get(cid), "text": text} for cid, text in lines]}]}]}
    os.makedirs(os.path.join(folder, ".screenplay"), exist_ok=True)
    path = os.path.join(folder, ".screenplay", f"c{n:02d}")
    with open(path + ".json", "w") as f:
        json.dump(doc, f)
    open(path + ".md", "w").write("old\n")


def load(folder, n):
    with open(os.path.join(folder, ".screenplay", f"c{n:02d}.json")) as f:
        return json.load(f)


def first_pass(folder):
    return series_cast.absorb_saved(series_cast.empty("Tea Shop", "Tea_Shop"), folder, "Tea Shop",
                                    write_back=True, accept=series_cast.not_flagged)[0]


def ids(doc):
    return {b["source"][:3]: dict(b["linked"]) for b in doc["books"]}


class Model:
    """Answers with {chapter: rows, or a function of the prompt}; a row is (word, kind, who, quote)."""

    def __init__(self, answers):
        self.answers, self.prompts = answers, []

    def __call__(self, prompt, what):
        self.prompts.append((what, prompt))
        got = self.answers.get(re.search(r"c\d\d", what)[0], [])
        got = got(prompt) if callable(got) else got
        return {"names": [dict(zip(("called", "kind", "who", "quote"), r)) for r in got]} if isinstance(got, list) else got


TALK = [("C1", f"The tea is warm {i}.") for i in range(6)]


def test_a_later_name_reaches_an_unnamed_person(tmp):
    """The reader missed the name in c01; c02 has it printed. c03's person has no name in the text."""
    d = os.path.join(tmp, "Tea Shop")
    chapter(d, 1, {"C1": (None, LOOK), "C2": ("Mori", "long blonde hair")},
            TALK + [("C2", "Wait, Yamada-san!"), ("C2", "Sit down, honey."), ("C1", "Yes, sensei.")])
    chapter(d, 2, {"C1": ("Yamada", LOOK)}, TALK)
    chapter(d, 3, {"C1": (None, LOOK)}, TALK)
    chapter(d, 4, {"C1": (None, LOOK)}, TALK + [("C2", "Yamada!")], flagged=True)
    doc = first_pass(d)
    before = ids(doc)
    assert before["c01"]["C1"] != before["c02"]["C1"] and "c04" not in before
    model = Model({"c01": [("Yamada-san", "family", "C1", "Wait, Yamada-san!"), ("honey", "given", "C1", "Sit down, honey."),
                           ("Sensei", "nickname", "C2", "Yes, sensei.")],
                   "c03": [("Yamada", "family", "C1", "Yamada, over here.")]})
    found, joined, changed, failed = cast_links.second_pass(d, doc, model)
    after = ids(doc)
    assert (found, joined, failed) == (1, [], 0) and changed == 3, (found, joined, changed)
    assert after["c01"]["C1"] == after["c02"]["C1"] == before["c02"]["C1"] and after["c01"]["C2"] == before["c01"]["C2"]
    assert after["c03"] == before["c03"] and doc["conflicts"] == []  # its quote is not in that chapter
    one = load(d, 1)
    for key in ("cast", "raw_cast"):
        assert one[key]["C1"]["name"] == "Yamada" and one[key]["C1"]["name_from"] == "second pass"
        assert one[key]["C1"]["series_id"] == after["c01"]["C1"] and "name_from" not in one[key]["C2"]
    # What each calls the other is kept; the model's wrong kinds are corrected.
    assert [(r["name"], r["kind"], r["by"]) for r in one["cast"]["C1"]["called"]] == [
        ("YAMADA", "family", ["C2"]), ("HONEY", "pet", ["C2"])], one["cast"]["C1"]["called"]
    assert [(r["name"], r["kind"], r["by"]) for r in one["cast"]["C2"]["called"]] == [("SENSEI", "title", ["C1"])]
    person = next(p for p in doc["characters"] if p["id"] == after["c01"]["C1"])
    assert person["called"][1] == {"name": "HONEY", "kind": "pet", "by": [after["c01"]["C2"]], "in": ["c01.cbz"]}
    pan = one["pages"][0]["panels"][0]
    assert pan["characters"] == ["Yamada", "Mori"] and pan["series_ids"] == [after["c01"][c] for c in ("C1", "C2")]
    assert pan["dialogue"][0]["speaker"] == "Yamada"
    md = open(os.path.join(d, ".screenplay", "c01.md")).read()
    assert "also called: Honey (pet name, by Mori)" in md and "Sensei (title, by Yamada)" in md, md
    assert load(d, 4)["cast"]["C1"]["name"] is None and not any("c04" in what for what, _ in model.prompts)
    # The people were listed both ways round; the same question is not asked again.
    assert len(model.prompts) == 6 and model.prompts[0][1].index("- C1:") < model.prompts[0][1].index("- C2:")
    assert model.prompts[1][1].index("- C1:") > model.prompts[1][1].index("- C2:")
    again = json.loads(json.dumps(doc))
    assert cast_links.second_pass(d, doc, model) == (0, [], 0, 0) and len(model.prompts) == 6 and doc == again
    # A rebuild does not take a recovered name for a printed one.
    rebuilt = ids(series_cast.rebuild_from_screenplays(d, accept=series_cast.not_flagged))
    assert rebuilt["c01"]["C1"] != rebuilt["c02"]["C1"], rebuilt


def test_answers_that_are_refused(tmp):
    man, woman = "tall man, short dark hair", "woman, short dark hair"
    yamada = [("Yamada", "family", "C1", "Yamada!")]

    def by_order(prompt):
        return [("Yamada", "family", "C1" if prompt.index("- C1:") < prompt.index("- C3:") else "C3", "Yamada!")]
    cases = [
        # the unnamed one's look, more lines, more people, the answer, linked, named, the reason recorded
        (woman, [("C2", "Yamada!")], {}, yamada, True, "Yamada", None),
        (man, [("C2", "Yamada!")], {}, yamada, False, "Yamada", "look"),
        (woman, [("C2", "Hello there.")], {}, [("Yamada", "family", "C1", "Hello there.")], False, None, None),
        (woman, [("C1", "Yamada is late.")], {}, [("Yamada", "family", "C1", "Yamada is late.")], False, None, "themselves"),
        (woman, [("C1", "I'm Yamada.")], {}, [("Yamada", "family", "C1", "I'm Yamada.")], True, "Yamada", None),
        (woman, [("C2", "Yamada!")], {"C3": ("Yamada", woman)}, yamada, False, None, "someone else"),
        (woman, [("C2", "Yamada!"), ("C3", "Yes?"), ("C3", "Tea?")], {"C3": (None, woman)}, by_order, False, None, None),
        (woman, [], {}, "not an object", False, None, None),
        (woman, [("C2", "Hey, boss!")], {}, [("boss", "nickname", "C1", "Hey, boss!")], False, None, None),
        # A nickname needs a shared mark (glasses, a hairstyle) to link; it still names the person.
        (woman, [("C2", "Yamada!")], {}, [("Yamada", "nickname", "C1", "Yamada!")], False, "Yamada", None),
    ]
    for i, (look, extra, people, answer, link, name, reason) in enumerate(cases):
        d = os.path.join(tmp, f"case{i}")
        chapter(d, 1, {"C1": (None, look), **people}, TALK + extra)
        chapter(d, 2, {"C1": ("Yamada", woman)}, TALK)
        doc = first_pass(d)
        before = ids(doc)
        cast_links.second_pass(d, doc, Model({"c01": answer}))
        assert (ids(doc)["c01"]["C1"] != before["c01"]["C1"]) is link, (i, ids(doc))
        assert load(d, 1)["cast"]["C1"]["name"] == name, (i, load(d, 1)["cast"])
        got = [c["reason"] for c in doc["conflicts"] if c["reason"].startswith("second pass")]
        assert (len(got) == 1 and reason in got[0]) if reason else not got, (i, got)


def test_a_second_name_of_someone_named(tmp):
    """Mori's given name is used where the unnamed clerk stands too. The reader even wrote it into the
    clerk's look; the model is not shown that."""
    d = os.path.join(tmp, "given")
    chapter(d, 1, {"C1": (None, LOOK + "; named Rei"), "C2": ("Mori", "long blonde hair")},
            TALK + [("C2", "Tea?"), ("C3", "You never change, Rei.")])
    chapter(d, 2, {"C1": ("Mori", "long blonde hair"), "C2": (None, LOOK)},
            [("C2", f"More tea {i}?") for i in range(6)] + [("C3", "Rei! Over here.")])
    model = Model({"c01": [("Rei", "given", "C2", "You never change, Rei.")],
                   "c02": [("Rei", "given", "C2", "Rei! Over here.")]})  # wrong: it is Mori, known from c01
    doc = first_pass(d)
    assert cast_links.second_pass(d, doc, model)[0] == 0
    assert not any("named Rei" in prompt for _, prompt in model.prompts) and "glasses" in model.prompts[0][1]
    assert load(d, 1)["cast"]["C1"]["name"] is None and load(d, 2)["cast"]["C2"]["name"] is None
    assert [(c["source"], c["name"]) for c in doc["conflicts"]] == [("c02.cbz", "REI")], doc["conflicts"]
    mori = next(p for p in doc["characters"] if p["name"] == "Mori")
    assert ("REI", "given") in [(r["name"], r["kind"]) for r in mori["called"]]
    # And in a chapter where only that second name is used, it finds her.
    chapter(d, 3, {"C1": (None, "long blonde hair")}, TALK + [("C2", "Rei, wait!")])
    doc = series_cast.absorb_saved(doc, d, "Tea Shop", write_back=True)[0]
    del model.answers["c02"]
    doc["books"][1].pop("called"), doc["books"][1].pop("called_sha")
    model.answers["c03"] = [("Rei", "given", "C1", "Rei, wait!")]
    assert cast_links.second_pass(d, doc, model)[0] == 1 and ids(doc)["c03"]["C1"] == mori["id"], ids(doc)


def test_new_names_and_anthologies(tmp):
    """A name nobody had yet joins the chapters that each print it; another author's does not. A
    chapter whose answer is unusable is asked again next time, and does not stop the others."""
    d = os.path.join(tmp, "Anthology")
    for n, author in ((1, "a"), (2, "a"), (3, "b"), (4, "a")):
        chapter(d, n, {"C1": (None, LOOK)}, TALK + [("C2", "Hurry up, Sato!")], author=author)
    doc = first_pass(d)

    def broken(prompt):
        raise SystemExit("names in c04 failed")
    said = [("Sato", "family", "C1", "Hurry up, Sato!")]
    model = Model({"c01": said, "c02": said, "c03": said, "c04": broken})
    found, _, _, failed = cast_links.second_pass(d, doc, model)
    assert (found, failed) == (3, 1)
    got = {k: v["C1"] for k, v in ids(doc).items()}
    assert got["c01"] == got["c02"] != got["c03"] and got["c04"] not in (got["c01"], got["c03"]), got
    assert load(d, 1)["cast"]["C1"]["name"] == "Sato"
    model.answers["c04"] = said
    assert cast_links.second_pass(d, doc, model)[0] == 1 and ids(doc)["c04"]["C1"] == got["c01"]
    # Low memory or a busy server stops the pass (exit 75), so it is run again later.
    def busy(prompt):
        raise SystemExit(75)
    try:
        cast_links.second_pass(d, first_pass(d), Model({"c01": busy}))
        raise AssertionError("it went on")
    except SystemExit as e:
        assert e.code == 75


def test_short_and_long_names(tmp):
    other = "long blonde hair, ponytail"

    def run(name, *chapters):
        d = os.path.join(tmp, name)
        for n, (who, look, evidence, author) in enumerate(chapters, 1):
            chapter(d, n, {"C1": (who, look)}, [("C1", "Tea?")],
                    [("addressed", e, "C1", "C2") for e in evidence], author=author)
        doc = first_pass(d)
        _, joined, _, _ = cast_links.second_pass(d, doc, Model({}))
        got = ids(doc)
        return joined, len({v["C1"] for v in got.values()}), doc, d
    # c01 is called by both parts, c03 has them together.
    joined, n, doc, d = run("both-parts", ("Hana", LOOK, ("Hana", "Yamada"), "a"), ("Hana", LOOK, ("Hana",), "a"),
                            ("Yamada Hana", LOOK, ("Yamada Hana",), "a"))
    assert joined == [("HANA", "YAMADA HANA")] and n == 1 and not doc["conflicts"], (joined, n, doc["conflicts"])
    assert [p["name"] for p in doc["characters"]] == ["Yamada Hana"], doc["characters"]
    assert load(d, 1)["cast"]["C1"]["name"] == "Hana"  # what the chapter says stays
    assert load(d, 1)["cast"]["C1"]["series_id"] == load(d, 3)["cast"]["C1"]["series_id"]
    # The long name's own chapter uses the short one, and the looks share a mark.
    assert run("mark", ("Hana", LOOK, ("Hana",), "a"), ("Yamada Hana", LOOK, ("Yamada Hana", "Hana"), "a"))[1] == 1
    # Not enough: only a shared word; no shared mark; two long names; another author; other hair.
    both = ("Hana", "Yamada")
    for i, chapters in enumerate((
            (("Hana", LOOK, ("Hana",), "a"), ("Yamada Hana", LOOK, ("Yamada Hana",), "a")),
            (("Hana", "dark hair", ("Hana",), "a"), ("Yamada Hana", "dark hair", ("Yamada Hana", "Hana"), "a")),
            (("Hana", LOOK, both, "a"), ("Yamada Hana", LOOK, both, "a"), ("Mori Hana", LOOK, both, "a")),
            (("Hana", LOOK, both, "a"), ("Yamada Hana", LOOK, both, "b")),
            (("Hana", LOOK, both, "a"), ("Yamada Hana", other, both, "a")))):
        joined, n, _, _ = run(f"no{i}", *chapters)
        assert joined == [] and n == len(chapters), (i, joined, n)


def with_pictures(folder, n, hair):
    """Give a saved chapter its book: six pages with one head of C1, and the Magiv3 marks for them."""
    path = os.path.join(folder, f"c{n:02d}.cbz")
    im = Image.new("RGB", (200, 200), "white")
    ImageDraw.Draw(im).rectangle((20, 20, 120, 60), fill=hair)
    labels = [f"{k:03d}" for k in range(1, 7)]
    with zipfile.ZipFile(path, "w") as z:
        for label in labels:
            with z.open(label + ".png", "w") as f:
                im.save(f, "PNG")
    marks = {"format": sidecar.MAGIV_FORMAT, "book_key": f"key{n}", "pages": [
        {"page": p, "detections": {"characters": [[20, 20, 120, 130]], "character_cluster_labels": [0]}} for p in labels]}
    files = sidecar.paths(path)
    os.makedirs(os.path.dirname(files["magiv"]), exist_ok=True)
    with open(files["magiv"], "w") as f:
        json.dump(marks, f)
    doc = load(folder, n)
    doc["book_key"] = f"key{n}"
    doc["pages"] = [dict(doc["pages"][0], page=labels[0], people={"A": "C1"})] + [
        {"page": p, "people": {"A": "C1"}, "panels": []} for p in labels[1:]]
    with open(files["screenplay"], "w") as f:
        json.dump(doc, f)


def test_hair_in_the_pictures(tmp):
    """Chapters saved before hair was looked at get it from the book beside them. The same tone is as
    good as a shared mark for a short and a long name; the opposite tone keeps them apart."""
    def run(name, *hair, look="dark hair"):
        d = os.path.join(tmp, name)
        chapter(d, 1, {"C1": ("Hana", look)}, [("C1", "Tea?")], [("addressed", "Hana", "C1", "C2")])
        chapter(d, 2, {"C1": ("Yamada Hana", look)}, [("C1", "Tea?")],
                [("addressed", e, "C1", "C2") for e in ("Yamada Hana", "Hana")])
        for n, color in enumerate(hair, 1):
            with_pictures(d, n, color)
        doc = first_pass(d)
        return cast_links.second_pass(d, doc, Model({}))[1], doc, d
    assert run("none")[0] == []
    joined, doc, d = run("same", "black", "black")
    assert joined == [("HANA", "YAMADA HANA")], joined
    assert load(d, 1)["cast"]["C1"]["hair_seen"] == {"dark": 6, "light": 0}
    assert doc["books"][0]["people"]["C1"]["hair_seen"] == {"dark": 6, "light": 0}, doc["books"][0]
    assert run("other", "black", "white")[0] == []
    assert len(run("mark", look=LOOK)[0]) == 1 and run("mark-other", "black", "white", look=LOOK)[0] == []
    # Marks made for other pages are not used.
    marks = sidecar.paths(os.path.join(d, "c01.cbz"))["magiv"]
    saved = {"c01.cbz": dict(load(d, 1), book_key="else")}
    saved["c01.cbz"]["raw_cast"] = {"C1": {"look": "dark hair"}}
    assert os.path.isfile(marks) and cast_links.look_at_pictures(d, {"books": []}, saved) == 0


with tempfile.TemporaryDirectory(prefix="cast-links-test-") as tmp:
    test_a_later_name_reaches_an_unnamed_person(tmp)
    test_answers_that_are_refused(tmp)
    test_a_second_name_of_someone_named(tmp)
    test_new_names_and_anthologies(tmp)
    test_short_and_long_names(tmp)
    test_hair_in_the_pictures(tmp)
print("ok")
