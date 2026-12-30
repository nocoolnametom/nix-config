"""Test of linking people without a printed name by partner and picture (cast_partners.py), with
invented chapters, plain coloured pictures and a fake model.

Offline. Run: python3 -I pkgs/build-cbz-summary/cast_partners.test.py  (needs Pillow)
"""
import base64
import io
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from PIL import Image  # noqa: E402

import cast_partners  # noqa: E402
import screenplay  # noqa: E402

DARK, FAIR = "long dark hair", "short blonde hair, glasses"
HER = ("S1", "Yamada", "female", DARK)


def build(folder, *chapters):
    """Each chapter: {ID: (series ID, name, sex, look)}, and optionally the panels as lists of IDs.
    Every person speaks six times. Returns (registry, saved screenplays)."""
    doc, saved, known = {"key": "Tea", "books": [], "characters": []}, {}, {}
    for n, chapter in enumerate(chapters, 1):
        cast, panels = chapter if isinstance(chapter, tuple) else (chapter, [list(chapter)] * 6)
        source = f"c{n:02d}.cbz"
        raw = {cid: {"name": name, "look": look, **({"sex": sex, "sex_shown_by": "body"} if sex else {})}
               for cid, (_, name, sex, look) in cast.items()}
        saved[source] = {"raw_cast": raw, "cast": raw, "pages": [{"page": "1", "panels": [
            {"character_ids": ids, "dialogue": [{"speaker_id": c, "text": "Tea?"} for c in ids]} for ids in panels]}]}
        doc["books"].append({"source": source, "author": "a", "linked": {c: v[0] for c, v in cast.items()},
                             "people": {c: {"name": v[1], "look": v[3], "lines": 6} for c, v in cast.items()}})
        for sid, name, _, _ in cast.values():
            known.setdefault(sid, name)
    for i, (sid, name) in enumerate(known.items()):
        rel = os.path.join("crops", f"{sid}-1.jpg")
        path = os.path.join(folder, ".series-cast", rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        Image.new("RGB", (40, 40), (20 + 40 * i, 60, 60)).save(path)
        doc["characters"].append({"id": sid, "name": name, "crops": [rel]})
    return doc, saved


class Model:
    """Says same for the pairs of pictures (counted in the order the people were added) in same."""

    def __init__(self, *same):
        self.same, self.asked = [set(p) for p in same], []

    def __call__(self, messages, limit):
        got = []
        for part in messages[0]["content"][1:]:
            im = Image.open(io.BytesIO(base64.b64decode(part["image_url"]["url"].split(",")[1])))
            got.append(round((im.getpixel((100, 200))[0] - 20) / 40))
        self.asked.append(tuple(got))
        if self.same == [{"down"}]:
            raise OSError("no server")
        return json.dumps({"same": self.same == [{"always first"}] and got[0] < got[1] or set(got) in self.same}), {}, 0


def run(*chapters, same=({1, 2},), again=False):
    with tempfile.TemporaryDirectory(prefix="cast-partners-test-") as folder:
        doc, saved = build(folder, *chapters)
        model = Model(*same)
        joined = cast_partners.link(folder, doc, saved, model)
        if again:
            n = len(model.asked)
            for book, links in zip(doc["books"], again):
                book["linked"] = dict(links)
            assert cast_partners.link(folder, doc, saved, model) == joined and len(model.asked) == n, "asked again"
        return joined, model, doc


def man(sid, name=None, sex="male", look=FAIR):
    return (sid, name, sex, look)


assert "two chapters" in cast_partners.HEADS_PROMPT and "two numbers" not in cast_partners.HEADS_PROMPT
# He is named in c01 only. Same partner, sex, hair and picture: one person. Asked both ways, once.
one, two = {"C1": HER, "C2": man("S2", "Mori")}, {"C1": HER, "C5": man("S3")}
joined, model, doc = run(one, two, again=[{"C1": "S1", "C2": "S2"}, {"C1": "S1", "C5": "S3"}])
assert joined == [("S2", "S3")] and doc["books"][1]["linked"] == {"C1": "S1", "C5": "S2"}, joined
assert sorted(model.asked) == [(1, 2), (2, 1)] and list(doc["compared"].values()) == [True]
assert cast_partners.share_names(doc) == {"c02.cbz": {"C5": "Mori"}} and cast_partners.share_names(doc) == {}
# The reader's words for his hair were wrong; the pictures decide.
assert run(one, {"C1": HER, "C5": man("S3", look="long dark hair")})[0] == [("S2", "S3")]
# Nobody knows his name: he is still one person in three chapters.
joined, _, doc = run(*({"C1": HER, "C2": man(s)} for s in ("S2", "S3", "S4")), same=({1, 2}, {1, 3}, {2, 3}))
assert len(joined) == 2 and len({b["linked"]["C2"] for b in doc["books"]}) == 1, joined

other = ("S9", "Sato", "female", DARK)
crowd = {"C1": HER, "C5": man("S3"), "C6": man("S4", "Ito")}
refused = {
    "the pictures differ": ((one, two), ()),
    "only one order says same": ((one, two), ({"always first"},)),
    "another sex": ((one, {"C1": HER, "C5": man("S3", sex="female")}), None),
    "the sex was not shown": ((one, {"C1": HER, "C5": man("S3", sex=None)}), None),
    "another partner": ((one, {"C1": other, "C5": man("S3")}), None),
    "hardly together": ((one, (two, [["C1", "C5"]] * 3 + [["C1"]] * 4 + [["C5"]] * 4)), None),
    "always with others too": ((one, (crowd, [["C1", "C5", "C6"]] * 6)), None),
    "has another name": ((one, {"C1": HER, "C5": man("S3", "Sato")}), None),
    "in one chapter together": (({**one, "C3": man("S3")},), None),
}
for why, (chapters, same) in refused.items():
    joined, model, doc = run(*chapters, same=({1, 2}, {1, 3}, {2, 3}) if same is None else same)
    assert joined == [] and (same is not None or model.asked == []), (why, joined, model.asked)
# Two people of other chapters look like him: neither.
joined, model, _ = run(one, {"C1": HER, "C2": man("S4", "Ito")}, two, same=({1, 3}, {2, 3}))
assert joined == [] and len(model.asked) == 4, joined
# No answer from the server is not kept as a no.
joined, _, doc = run(one, two, same=({"down"},))
assert joined == [] and "compared" not in doc
print("ok")
