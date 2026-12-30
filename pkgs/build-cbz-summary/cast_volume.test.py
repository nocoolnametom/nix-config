"""Test of naming people from all chapters together (cast_volume.py, and the second pass around it)
with invented chapters.

Offline. Run: python3 -I pkgs/build-cbz-summary/cast_volume.test.py  (needs Pillow)
"""
import copy
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cast_links  # noqa: E402
import cast_volume  # noqa: E402
import screenplay  # noqa: E402
import series_cast  # noqa: E402

DARK, FAIR = "long dark hair", "short blonde hair"
SAN = "Good morning, {}-san."


def chapter(people, evidence, author="a", lines=6, says=()):
    """people: {ID: (saved name, sex or None, look)}; evidence: [(kind, name, who, by, quote)]"""
    cast = {}
    for cid, (name, sex, look) in people.items():
        cast[cid] = {"name": name, "look": look, "role": "clerk"}
        if sex:
            cast[cid].update(sex=sex, sex_shown_by="body")
    label = {cid: c["name"] or f"{cid} ({c['look']})" for cid, c in cast.items()}
    talk = [(cid, f"Tea number {i}.") for cid in people for i in range(lines)] + list(says)
    return {"author": author, "cast": copy.deepcopy(cast), "raw_cast": cast, "content_check": {"flagged": False},
            "index": {"synopsis": "Tea is made."}, "made_with": {"pages": "p", "summary": "s"},
            "pages": [{"page": "1", "name_evidence": [
                {"kind": k, "name": n, "who": who, "speaker": by, "quote": q} for k, n, who, by, q in evidence],
                "panels": [{"characters": list(label.values()), "character_ids": list(people),
                            "description": " and ".join(label.values()) + " make tea.",
                            "dialogue": [{"speaker_id": cid, "speaker": label[cid], "text": t} for cid, t in talk]}]}]}


def call(name, who, by):
    return ("addressed", name, who, by, SAN.format(name))


def clear(look=DARK, author="a"):
    """A chapter that shows well that Yamada is the woman; the man has no name."""
    return chapter({"C1": ("Yamada", "female", look), "C2": (None, "male", FAIR)}, [call("Yamada", "C1", "C2")] * 3, author)


def changed(*chapters):
    got = cast_volume.changes({f"c{n:02d}.cbz": c for n, c in enumerate(chapters, 1)})
    return {(s[:3], cid): (old, new) for s, rows in got.items() for cid, (old, new, _, _) in rows.items()}


def test_names_no_longer_counted():
    """A name saved by an older version goes when what it rested on no longer counts, and its real
    owner gets it. The saved pages are enough for that."""
    cry = chapter({"C1": ("Yamada", "male", FAIR), "C2": (None, "female", DARK)}, [
        ("name_card", "Yamada", "C1", None, "Yamada!"), *[call("Yamada", "C2", "C1")] * 3], says=[("C1", "Yamada!")])
    cry["pages"][0]["panels"][0]["dialogue"][-1]["type"] = "thought"
    assert changed(cry) == {("c01", "C1"): ("Yamada", None), ("c01", "C2"): (None, "Yamada")}, changed(cry)
    title = chapter({"C1": ("Mom", "female", DARK)}, [("addressed", "Mom", "C1", "C2", "Right, Mom?")])
    assert changed(title) == {("c01", "C1"): ("Mom", None)}, changed(title)


def test_lines():
    """What one line says by itself."""
    key = screenplay.name_key
    assert key("Hanako...san") == key("HANAKO\u2026 SAN") == key("H-Hanako-san") == key("Ha-Hanako") == "HANAKO"
    assert key("Jos\u00e9") == "JOSE" and screenplay.reader_name("JOS\u00c9 MORI") == "Jose Mori"
    assert key("Jo-Jo") == "JOJO" and key("Al-phonse Mori") == "ALPHONSE MORI" and key("Mr. Mori") == "MR MORI"
    for quote, own in (("I'm Mori.", True), ("I\u2019m Mori!", True), ("My name is... Mori.", True), ("Someone such as I... Mori.", True),
                       ("Call me Mori.", True), ("Don't call me Mori!", False), ("I'm Mori's sister.", False),
                       ("I'm sorry, Mori.", False), ("I'm... Mori-san, wait!", False), ("I am Mori-san's clerk.", False),
                       ("Mori, I'm late.", False)):
        assert screenplay.introduces(quote, "MORI") is own, quote

    def names(*rows):
        return screenplay.resolve_names([{"page": "1", "name_evidence": [
            {"kind": k, "name": n, "who": who, "speaker": by, "quote": q} for k, n, who, by, q in rows]}])[0]
    # The reader filed an introduction as a mention; it named nobody, and counted against the speaker.
    assert names(("mentioned", "Mori", None, "C2", "Someone such as I... Mori.")) == {"C2": "MORI"}
    assert names(("mentioned", "Mori", "C1", "C2", "I'm Mori.")) == {}  # the reader says it is C1
    # Nobody introduces themselves with an honorific.
    assert names(("self_intro", "Mori", "C1", "C1", "Mori... san...")) == {}
    assert names(call("Yamada", "C1", "C2"), ("addressed", "YAMADASAN", "C1", "C2", "Yamada...san")) == {"C1": "YAMADA"}
    assert names(("addressed", "Yamadaaa", "C1", "C2", "Yamadaaa!"), *[call("Yamada", "C1", "C2")] * 2) == {"C1": "YAMADA"}
    assert names(call("Musan", "C1", "C2")) == {"C1": "MUSAN"} and names(call("Shizusan", "C1", "C2")) == {"C1": "SHIZUSAN"}


def test_swapped_people():
    pair = {"C1": (None, "female", DARK), "C5": ("Yamada", "male", FAIR)}
    swapped = chapter(pair, [call("Yamada", "C5", "C1")])
    # Alone, the chapter cannot tell. With the others, its only line had the two people swapped.
    assert changed(swapped) == {}
    fixed = {("c03", "C1"): (None, "Yamada"), ("c03", "C5"): ("Yamada", None)}
    assert changed(clear(), clear(), swapped) == fixed, changed(clear(), clear(), swapped)
    assert changed(clear(), swapped, clear()) == {("c02", c): v for (_, c), v in fixed.items()}
    # Not from another author's story, nor when the pages did not show who is a man or a woman.
    assert changed(clear(author="b"), clear(author="b"), swapped) == {}
    guess = chapter({"C1": (None, None, "female, " + DARK), "C5": ("Yamada", None, "male, " + FAIR)}, [call("Yamada", "C5", "C1")])
    for person in guess["raw_cast"].values():
        person["look"] = person["look"].replace(DARK, "long hair").replace(FAIR, "short hair")
    assert changed(clear(), clear(), guess) == {}, changed(clear(), clear(), guess)
    # Two women could be meant: the wrong name goes, and nobody gets it.
    two = chapter({**pair, "C6": (None, "female", DARK)}, [call("Yamada", "C5", None)])
    assert changed(clear(), clear(), two) == {("c03", "C5"): ("Yamada", None)}, changed(clear(), clear(), two)
    # The same lines voted on again are no reason to give up a saved name, or to move it.
    again = chapter({"C1": ("Mori", "female", DARK), "C2": (None, "male", FAIR)}, [
        ("name_card", "Tea Lady", "C1", None, "Tea Lady"), call("Mori", "C2", "C1"), call("Mori", "C2", "C1")])
    assert changed(again) == {}, changed(again)
    # Evidence that disagrees too much settles nothing.
    other = chapter({"C1": (None, "female", DARK), "C2": ("Yamada", "male", FAIR)}, [call("Yamada", "C2", "C1")] * 3)
    assert changed(clear(), other) == {}, changed(clear(), other)


def test_only_one_it_can_be():
    said = [("mentioned", "Yamada", None, None, "Yamada-san's desk")]
    man = (None, "male", FAIR)
    assert changed(clear(), clear(), chapter({"C1": (None, "female", DARK), "C2": man}, said)) == {("c03", "C1"): (None, "Yamada")}
    refused = [
        ({"C1": (None, "female", DARK), "C3": (None, "female", DARK), "C2": man}, said),  # either of them
        ({"C1": (None, "female", DARK), "C3": (None, None, DARK), "C2": man}, said),      # C3 may be her
        ({"C1": (None, None, DARK), "C2": man}, said),                                       # not shown to be a woman
        ({"C1": (None, "female", FAIR), "C2": man}, said),                                  # other hair
        ({"C1": (None, "female", DARK), "C2": man}, []),                                    # the name is not printed
        ({"C1": (None, "female", DARK), "C2": man}, [("addressed", "Yamada", None, "C1", "Yamada!")] * 2),  # she says it
        ({"C1": ("Mori", "female", DARK), "C2": man}, said + [call("Mori", "C1", "C2")]),  # she has a name
    ]
    for i, (people, evidence) in enumerate(refused):
        assert changed(clear(), clear(), chapter(people, evidence)) == {}, i
    # One chapter with one line is not enough to know a name by.
    weak = chapter({"C1": ("Yamada", "female", DARK)}, [call("Yamada", "C1", "C2")])
    assert changed(weak, chapter({"C1": (None, "female", DARK), "C2": man}, said)) == {}


def test_hair_in_the_pictures():
    """What the heads show (people.hair_tone) counts beside the words for the hair."""
    said = [("mentioned", "Yamada", None, None, "Yamada-san's desk")]

    def book(maker, dark, light, look=DARK):
        doc = maker(look)
        for cast in (doc["cast"], doc["raw_cast"]):
            cast["C1"]["hair_seen"] = {"dark": dark, "light": light}
        return doc

    def unnamed(look):
        return chapter({"C1": (None, "female", look), "C2": (None, "male", FAIR)}, said)
    known = [book(clear, 9, 0), book(clear, 9, 0)]
    hers = {("c03", "C1"): (None, "Yamada")}
    assert changed(*known, book(unnamed, 9, 0)) == hers
    # The words agree, but the pictures show someone else.
    assert changed(*known, book(unnamed, 0, 9)) == {}
    # Words that several people under one ID, or the pictures, do not bear out count neither way.
    assert changed(clear(FAIR), clear(FAIR), unnamed(DARK)) == {}
    assert changed(clear(FAIR), clear(FAIR), book(unnamed, 5, 5)) == hers
    assert changed(clear(FAIR), clear(FAIR), book(unnamed, 0, 9)) == hers


def test_an_id_of_several_people():
    """Someone who is spoken to by a name that cannot be theirs may be several people: being the only
    one left is then no reason for another name."""
    said = [("mentioned", "Yamada", None, None, "Yamada-san's desk")]
    man = (None, "male", FAIR)
    mori = chapter({"C1": ("Mori", "female", FAIR), "C2": man}, [call("Mori", "C1", "C2")] * 3)
    last = {"C1": (None, "female", DARK), "C2": man}
    assert changed(clear(), clear(), mori, mori, chapter(last, said)) == {("c05", "C1"): (None, "Yamada")}
    got = changed(clear(), clear(), mori, mori, chapter(last, [*said, call("Mori", "C1", "C2")]))
    assert ("c05", "C1") not in got, got


def test_misread_names():
    people = {"C1": ("Yanada", "female", DARK), "C2": (None, "male", FAIR)}
    assert changed(clear(), clear(), chapter(people, [call("Yanada", "C1", "C2")])) == {("c03", "C1"): ("Yanada", "Yamada")}
    # The misread name on the man: it was hers, so he has none.
    wrong = chapter({"C1": ("Yamada", "female", DARK), "C2": ("Yanada", "male", FAIR)},
                    [call("Yamada", "C1", "C2"), call("Yanada", "C2", "C1")])
    assert changed(clear(), clear(), wrong) == {("c03", "C2"): ("Yanada", None)}, changed(clear(), clear(), wrong)
    # Someone of that name is introduced, or it is in two chapters: another person.
    real = chapter({"C1": ("Yanada", "male", DARK)}, [("self_intro", "Yanada", "C1", "C1", "I'm Yanada.")])
    twice = chapter({"C1": ("Yanada", "male", DARK)}, [call("Yanada", "C1", "C2")])
    assert changed(clear(), clear(), real) == {} and changed(clear(), clear(), twice, twice) == {}
    # A heading with her name in it.
    title = chapter({"C1": ("TEA TIME YAMADA", "female", DARK)}, [("name_card", "TEA TIME YAMADA", "C1", None, "Tea Time Yamada")])
    assert changed(clear(), clear(), title) == {("c03", "C1"): ("TEA TIME YAMADA", "Yamada")}
    assert changed(chapter({"C1": ("YAMADASAN MAIDEN NAME", "female", DARK)},
                           [("introduced", "Yamadasan Maiden Name", "C1", None, "Yamada-san (maiden name)")])) == {
        ("c01", "C1"): ("YAMADASAN MAIDEN NAME", "Yamada")}


def test_second_pass(tmp):
    """The names reach the sidecars and the registry; the summary is marked as old; a second time
    nothing changes, also after the chapter was added to the registry again."""
    d = os.path.join(tmp, "Tea Shop")
    os.makedirs(os.path.join(d, ".screenplay"))

    def path(n):
        return os.path.join(d, ".screenplay", f"c{n:02d}.json")

    def load(n):
        with open(path(n)) as f:
            return json.load(f)
    swapped = chapter({"C1": (None, "female", DARK), "C5": ("Yamada", "male", FAIR)}, [call("Yamada", "C5", "C1")])
    for n, doc in ((1, clear()), (2, clear()), (3, swapped)):
        with open(path(n), "w") as f:
            json.dump(dict(doc, source=f"c{n:02d}.cbz"), f)
        open(path(n)[:-4] + "md", "w").write("old\n")

    def first():
        return series_cast.absorb_saved(series_cast.empty("Tea Shop", "Tea_Shop"), d, "Tea Shop", write_back=True)[0]

    def links(doc):
        return {b["source"][:3]: b["linked"] for b in doc["books"]}
    doc = first()

    def ask(prompt, what):
        return {"names": []}
    found, _, changed, _ = cast_links.second_pass(d, doc, ask)
    got = links(doc)
    assert (found, changed) == (1, 3), (found, changed)
    assert got["c03"]["C1"] == got["c01"]["C1"] == got["c02"]["C1"] and got["c03"]["C5"] not in got["c01"].values(), got
    yamada = [p for p in doc["characters"] if p.get("name")]
    assert [p["name"] for p in yamada] == ["Yamada"] and yamada[0]["seen_in"] == ["c01.cbz", "c02.cbz", "c03.cbz"], yamada
    three = load(3)
    for key in ("cast", "raw_cast"):
        assert (three[key]["C1"]["name"], three[key]["C5"]["name"]) == ("Yamada", None), three[key]
        assert three[key]["C1"]["name_from"] == "volume" and three[key]["C1"]["series_id"] == got["c01"]["C1"]
    pan = three["pages"][0]["panels"][0]
    assert pan["characters"] == ["Yamada", f"C5 ({FAIR})"] and pan["dialogue"][0]["speaker"] == "Yamada", pan
    assert pan["dialogue"][-1]["speaker"] == f"C5 ({FAIR})" and "C5 make tea" in pan["description"], pan["description"]
    assert three["pages"][0]["name_evidence"] == swapped["pages"][0]["name_evidence"]  # as the reader wrote it
    assert [load(n)["made_with"] for n in (1, 2, 3)] == [{"pages": "p", "summary": "s"}] * 2 + [{"pages": "p"}]
    # The summary was written again.
    three["made_with"]["summary"] = "s"
    with open(path(3), "w") as f:
        json.dump(three, f)
    before, files = copy.deepcopy(doc), [open(path(n)).read() for n in (1, 2, 3)]
    assert cast_links.second_pass(d, doc, ask) == (0, [], 0, 0) and doc == before
    assert [open(path(n)).read() for n in (1, 2, 3)] == files
    # A registry built from these files takes the settled name for what it is, and finds it again.
    doc = first()
    assert links(doc)["c03"]["C1"] != links(doc)["c01"]["C1"]
    cast_links.second_pass(d, doc, ask)
    assert links(doc)["c03"]["C1"] == links(doc)["c01"]["C1"] and load(3)["made_with"].get("summary") == "s"


def test_names_of_women():
    """A man does not get a name like Hanako from a line that may be to someone else."""
    from people import name_is_hers
    assert all(map(name_is_hers, ("Hanako", "KEIKO"))) and not any(map(name_is_hers, ("Akihiko", "Kaneko", "Mori", "Ko", "Yamada Hanako")))
    people = {"C1": ("Yamada", "female", DARK), "C2": (None, "male", FAIR)}
    line = "Coming to the party, Hanako?"
    party = chapter(people, [call("Yamada", "C1", "C2")], says=[("C1", line)])
    assert changed(chapter(people, [call("Yamada", "C1", "C2"), call("Hanako", "C2", "C1")])) == {}
    doc = {"books": [{"source": "c01.cbz", "linked": {"C1": "S1", "C2": "S2"}, "called": [
        {"name": "HANAKO", "kind": "given", "who": "C2", "by": ["C1"], "quote": line}],
        "people": {"C1": {"name": "Yamada", "lines": 6}, "C2": {"name": None, "lines": 6}}}]}
    fits = cast_volume.fitting({"c01.cbz": party})
    assert cast_links.recover_names(copy.deepcopy(doc)) == [("c01.cbz", "C2")]
    assert cast_links.recover_names(doc, fits) == [] and "not a man" in doc["conflicts"][0]["reason"]


def test_lines_that_say_which():
    """Two women could be Yamada; one weak line says which."""
    two = chapter({"C1": (None, "female", DARK), "C6": (None, "female", DARK)}, [("mentioned", "Yamada", "C6", "C1", "Yamada is late.")])
    assert changed(clear(), clear(), two) == {("c03", "C6"): (None, "Yamada")}


def test_two_halves_of_a_name():
    """c02 has Yamada and Hana as two people; c01 prints Yamada Hana."""
    def run(second, together=False, author="a", look=DARK):
        one = chapter({"C1": ("Yamada Hana", "female", DARK)}, [])
        two = chapter({"C1": ("Yamada", "female", DARK), "C2": (*second, look)}, [], author)
        if not together:
            pan = two["pages"][0]["panels"][0]
            two["pages"][0]["panels"] = [{"character_ids": [c], "characters": [c], "dialogue": [
                d for d in pan["dialogue"] if d["speaker_id"] == c]} for c in ("C1", "C2")]
        doc = {"books": [{"source": f"c{n:02d}.cbz", "author": c["author"], "linked": {k: f"S{n}{k[1:]}" for k in c["cast"]},
                          "people": copy.deepcopy(c["cast"])} for n, c in ((1, one), (2, two))]}
        return cast_links.join_halves(doc, {"c01.cbz": one, "c02.cbz": two}), doc["books"][1]["linked"]
    both, linked = run(("Hana", "female"))
    assert both == {"c02.cbz": {"C1": "Yamada Hana", "C2": "Yamada Hana"}} and linked == {"C1": "S11", "C2": "S11"}, both
    for refused in (run(("Hana", "female"), together=True), run(("Hana", "male")), run(("Mori", "female")),
                    run(("Hana", "female"), author="b"), run(("Hana", "female"), look="short blonde hair")):
        assert refused[0] == {}, refused


def test_several_chapters_at_once():
    """Two chapters get her name in one pass: both go to the person who had it."""
    hidden = chapter({"C1": (None, "female", DARK), "C2": (None, "male", FAIR)}, [("mentioned", "Yamada", None, None, "Yamada's desk")])
    chapters = {f"c{n:02d}.cbz": c for n, c in enumerate((clear(), clear(), hidden, hidden), 1)}
    doc = {"characters": [], "books": [{"source": s, "author": "a", "people": copy.deepcopy(c["cast"]), "linked": {
        "C1": "S1" if n < 2 else f"S{n}1", "C2": f"S{n}2"}} for n, (s, c) in enumerate(chapters.items())]}
    cast_links.settle_names(doc, chapters)
    assert [b["linked"]["C1"] for b in doc["books"]] == ["S1"] * 4, doc["books"]


test_lines()
test_names_of_women()
test_lines_that_say_which()
test_two_halves_of_a_name()
test_names_no_longer_counted()
test_several_chapters_at_once()
test_swapped_people()
test_only_one_it_can_be()
test_hair_in_the_pictures()
test_an_id_of_several_people()
test_misread_names()
with tempfile.TemporaryDirectory(prefix="cast-volume-test-") as tmp:
    test_second_pass(tmp)
# A heading an older version took for a name gives way to the name in it, also when the reader did not
# say whose heading it is.
old = {"cast": {"C1": {"name": "Hanako Mori's Quiet Day"}}, "pages": [{"page": "1", "panels": [], "name_evidence": [
    {"kind": "name_card", "name": "Hanako Mori's Quiet Day", "who": None, "speaker": None, "quote": "Hanako Mori's Quiet Day"},
    {"kind": "addressed", "name": "Hanako Mori", "who": "C1", "speaker": None, "quote": "Hanako Mori!"}]}]}
assert cast_volume.changes({"a": old})["a"]["C1"][1] == "Hanako Mori", cast_volume.changes({"a": old})
print("ok")
