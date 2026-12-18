"""Tests for tags.py: vocabulary checks, normalizing, planning and the model pass (with a
fake model). Offline; standard library only.

Run:
  python3 -I pkgs/build-cbz-summary/tags.test.py
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tags  # noqa: E402

VOCAB = {
    "version": 1,
    "tags": {
        "Tea": {"description": "a character drinks or serves tea", "removable": True},
        "Green Tea": {"description": "the tea is green tea", "implies": ["Tea"], "aliases": ["Matcha"]},
        "No Cooking": {"description": "no cooking is shown anywhere; eating or drinking may still appear",
                       "excludes": ["Cooking"], "removable": True},
        "Cooking": {"description": "a character cooks a meal on the page", "removable": True},
        "Glasses": {"description": "a main character wears glasses", "aliases": ["Spectacles", "Megane"]},
        "Store Exclusive": {"suggest": False},
        "No Tea": {"description": "nobody drinks tea", "add": False, "removable": True},
        "Spread": {"detect": "double-page"},
        "Comedy": {"description": "played for laughs", "field": "Genre"},
    },
    "remove": ["Misc"],
}


def vocab(data=VOCAB):
    v = tags.parse_vocab(json.loads(json.dumps(data)))
    v["sha"] = "test"
    return v


def must_fail(data, *needles):
    try:
        tags.parse_vocab(data)
    except tags.VocabularyError as e:
        for n in needles:
            assert n in str(e), (n, str(e))
        return
    raise AssertionError(f"accepted {data}")


# Vocabulary checks name every problem.
must_fail({"tags": {}}, "non-empty")
must_fail({"tags": {"A": {"description": "x", "aliases": ["b"]}, "B": {"description": "y"}}},
          "alias 'b' of 'A' is already 'B'")
must_fail({"tags": {"A": {"description": "x", "implies": ["Nope"]}, "C": {}}},
          "implies unknown tag 'Nope'", "C: a suggested tag needs a description")
must_fail({"tags": {"A": {"suggest": False, "removable": True}}}, "A: removable needs suggest")
must_fail({"tags": {"A": {"detect": "colour"}}}, "A: detect must be one of")
must_fail({"tags": {"A": {"description": "x", "field": "Genres"}}, "remove": ["a"]},
          "field must be one of", "remove: 'a' is also")
must_fail({"tags": {"A": {"description": "x", "implies": ["B"], "excludes": ["B", "Z"]}, "B": {"description": "y"}}},
          "A: excludes a tag it implies", "excludes unknown tag 'Z'")
v = vocab()
assert v["tags"]["Cooking"]["excludes"] == ["No Cooking"], v["tags"]["Cooking"]  # both ways
assert tags.key("X-ray") == tags.key("x ray") == tags.key("X_Ray")

# Normalizing: aliases and case to the canonical name, the remove list dropped, unknown kept,
# a tag found in the wrong field moved to its own.
n = tags.normalize(v, {"Tags": ["spectacles", "No Cooking", "Misc", "Mystery", "comedy"], "Genre": ["Megane"]})
assert n["canonical"] == ["Glasses", "No Cooking", "Comedy"], n
assert n["dropped"] == ["Misc"] and n["unknown"] == [("Tags", "Mystery")], n
assert ("Tags: spectacles", "Glasses") in n["renamed"] and ("Tags: comedy", "Comedy") in n["renamed"], n

# Planning.
fields = {"Tags": ["Spectacles", "No Cooking", "Misc", "Mystery"], "Genre": ["comedy"]}
found = {"present": {"Green Tea": {"confidence": "certain", "pages": "001", "evidence": "matcha is served"},
                     "Cooking": {"confidence": "likely", "pages": "002", "evidence": "a pot on the stove"}},
         "contradicted": {"No Cooking": {"confidence": "certain", "pages": "002", "evidence": "Ann cooks dinner"}}}
p = tags.plan(v, fields)  # normalize only
assert p["fields"] == {"Tags": ["Glasses", "No Cooking", "Mystery"], "Genre": ["Comedy"]}, p
p = tags.plan(v, fields, found)
assert p["added"] == ["Green Tea"] and p["implied"] == ["Tea"] and p["removed"] == [], p
assert p["fields"]["Tags"] == ["Glasses", "No Cooking", "Mystery", "Green Tea", "Tea"], p
lines = tags.report(p, found)
assert "would add Green Tea (certain, pp. 001): matcha is served" in lines, lines
assert "not added (only likely) Cooking (likely, pp. 002): a pot on the stove" in lines, lines
assert any(x.startswith("contradicted, not removed (use --remove-tags) No Cooking") for x in lines), lines
assert "would drop Misc (the vocabulary removes it)" in lines and "unknown Tags value kept: Mystery" in lines
p = tags.plan(v, fields, found, "likely", remove_contradicted=True)
assert p["removed"] == ["No Cooking"] and "Cooking" in p["added"], p
assert p["fields"]["Tags"] == ["Glasses", "Mystery", "Cooking", "Green Tea", "Tea"], p
assert "would remove No Cooking (pp. 002): Ann cooks dinner" in tags.report(p, found), tags.report(p, found)

# Existing values stay in their own field, even one whose tag belongs to the other; a
# value in both fields stays in both, and a removed tag leaves both.
p = tags.plan(v, {"Tags": ["comedy", "No Cooking"], "Genre": ["Comedy", "No Cooking"]}, found, remove_contradicted=True)
assert p["fields"] == {"Tags": ["Comedy", "Green Tea", "Tea"], "Genre": ["Comedy"]}, p

# A contradicted tag that a remaining tag implies stays, and says why.
p = tags.plan(v, {"Tags": ["Green Tea", "Tea"]}, {"contradicted": {"Tea": {"evidence": "x"}}}, remove_contradicted=True)
assert p["removed"] == [] and p["kept"] == ["Tea"] and p["fields"]["Tags"] == ["Green Tea", "Tea"], p
# remove_from_tags_only drops a value from Tags but not from Genre; pending_removal values
# are kept and reported as waiting.
v2 = tags.parse_vocab(dict(VOCAB, remove_from_tags_only=["Manga"], pending_removal={"Big Sale": "shop"}))
p = tags.plan(v2, {"Tags": ["Manga", "big sale", "Glasses"], "Genre": ["Manga"]})
assert p["fields"] == {"Tags": ["big sale", "Glasses"], "Genre": ["Manga"]} and p["dropped"] == ["Manga"], p
assert "Tags value kept, waiting for a decision: big sale" in tags.report(p), tags.report(p)
must_fail(dict(VOCAB, remove_from_tags_only=["spectacles"]), "remove_from_tags_only: 'spectacles' is also")

# Excluding pairs. The model contradicting both sides of one (it did, on a real book: a tag
# for books without something and one for books with it) removes neither, and says so.
both = {"contradicted": {"Cooking": {"evidence": "x"}, "No Cooking": {"evidence": "y"}}}
p = tags.plan(v, {"Tags": ["No Cooking", "Cooking"]}, both, remove_contradicted=True)
assert p["removed"] == [] and p["conflicts"] == ["Cooking and No Cooking are both contradicted"], p
assert "not removed, needs a person: Cooking and No Cooking are both contradicted" in tags.report(p, both)
# A tag found certain removes the one it excludes (with removal on); otherwise it is not added.
cooks = {"present": {"Cooking": {"confidence": "certain", "pages": "4", "evidence": "Ann fries eggs"}}}
p = tags.plan(v, {"Tags": ["No Cooking"]}, cooks, remove_contradicted=True)
assert p["removed"] == ["No Cooking"] and p["added"] == ["Cooking"], p
assert "would remove No Cooking, excluded by Cooking (certain, pp. 4): Ann fries eggs" in tags.report(p, cooks), \
    tags.report(p, cooks)
p = tags.plan(v, {"Tags": ["No Cooking"]}, cooks)
assert p["removed"] == [] and p["added"] == [] and p["blocked"] == [("Cooking", "No Cooking")], p
assert any(x.startswith("not added Cooking (certain") for x in tags.report(p, cooks)), tags.report(p, cooks)
# Only "likely" is no reason to remove anything.
p = tags.plan(v, {"Tags": ["No Cooking"]}, {"present": {"Cooking": {"confidence": "likely"}}}, "likely", True)
assert p["removed"] == [] and p["blocked"] == [("Cooking", "No Cooking")], p
# Both sides found present: neither removed.
p = tags.plan(v, {"Tags": ["No Cooking"]},
              {"present": {"Cooking": {"confidence": "certain"}, "No Cooking": {"confidence": "certain"}}},
              remove_contradicted=True)
assert p["removed"] == [] and p["conflicts"] == ["No Cooking and Cooking are both found"], p

# Only removable tags are removed: an outfit the model argues away stays, and says so.
outfit = {"contradicted": {"Glasses": {"pages": "2", "evidence": "her eyewear is a visor, not glasses"}}}
p = tags.plan(v, {"Tags": ["Glasses"]}, outfit, remove_contradicted=True)
assert p["removed"] == [] and p["fields"]["Tags"] == ["Glasses"], p
assert "contradicted, kept (not removable) Glasses (pp. 2): her eyewear is a visor, not glasses" in tags.report(p, outfit)
# ...and a removable tag is not removed by exclusion either unless it is removable itself.
p = tags.plan(v, {"Tags": ["Glasses"]}, {"present": {"No Cooking": {"confidence": "certain"}}}, remove_contradicted=True)
assert p["removed"] == [], p

# An absence tag is judged (so it can be removed) but never added: a screenplay that missed a
# scene must not make a book "without" it.
p = tags.plan(v, {"Tags": []}, {"present": {"No Tea": {"confidence": "certain", "evidence": "x"}}})
assert p["added"] == [] and not any("No Tea" in x for x in tags.report(p, {"present": {"No Tea": {
    "confidence": "likely"}}})), p
assert "- No Tea: nobody drinks tea" in tags.tag_list(v)
p = tags.plan(v, {"Tags": ["No Tea"]}, {"contradicted": {"No Tea": {"evidence": "Ann pours tea"}}}, remove_contradicted=True)
assert p["removed"] == ["No Tea"], p

# Detector tags come from the pages, not the model: never in its list, added when found.
assert "Spread" not in tags.tag_list(v)
d = tags.detect(v, [("001", 200, 300), ("002", 400, 300), ("003", 410, 300)])
assert d == {"Spread": {"confidence": "certain", "pages": "002, 003", "evidence": "2 double-width page(s)",
                        "detected": True}}, d
assert tags.detect(v, [("001", 200, 300), ("002", 220, 300)]) == {}
p = tags.plan(v, {"Tags": []}, {"present": d})
assert p["added"] == ["Spread"], p
assert tags.reusable(dict(vocabulary_sha="test", summary_sha="s", reviewed=[], present={}), v, "s", ["Spread"])

# Tags the model may not judge are never added or removed.
p = tags.plan(v, {"Tags": ["Store Exclusive"]},
              {"present": {"Store Exclusive": {"confidence": "certain"}},
               "contradicted": {"Store Exclusive": {"evidence": "x"}}}, remove_contradicted=True)
assert p["fields"]["Tags"] == ["Store Exclusive"] and not p["added"] and not p["removed"], p

# The model pass: chunks by page, keeps only vocabulary names, merges chunks, and accepts a
# contradiction only for a tag the book has and only with evidence.
pages = [{"page": f"{k:03d}", "text": "x" * 40} for k in range(1, 6)]
prompts = []
answers = [
    {"present": [{"tag": "matcha", "confidence": "likely", "pages": "001", "evidence": "green cup"},
                 {"tag": "Not A Tag", "confidence": "certain"}, "junk",
                 {"tag": "Store Exclusive", "confidence": "certain"}],
     "contradicted": [{"tag": "No Cooking", "pages": "002", "evidence": ""},
                      {"tag": "Glasses", "pages": "001", "evidence": "not a tag the book has"}]},
    {"present": [{"tag": "Green Tea", "confidence": "certain", "pages": "003", "evidence": "she names it"}],
     "contradicted": [{"tag": "No Cooking", "pages": "004", "evidence": "Ann fries eggs"}]},
    {},
]


def call(prompt, what):
    prompts.append((prompt, what))
    return answers[len(prompts) - 1]


f = tags.find(v, ["No Cooking", "Comedy"], "Ann serves tea.", "ANN (host)", pages,
              lambda ps: "".join(p["text"] for p in ps), call, chunk_chars=100)
assert [w for _, w in prompts] == ["tags 1/3", "tags 2/3", "tags 3/3"], prompts
first = prompts[0][0]
assert "- Green Tea: the tea is green tea" in first and "Store Exclusive" not in first, first
assert "The book already has these tags: No Cooking, Comedy" in first and "pages 001 to 002" in first, first
assert f["present"] == {"Green Tea": {"confidence": "certain", "pages": "001, 003", "evidence": "she names it"}}, f
assert f["contradicted"] == {"No Cooking": {"confidence": "certain", "pages": "004", "evidence": "Ann fries eggs"}}, f
assert f["reviewed"] == ["No Cooking", "Comedy"] and f["calls"] == 3

# A cached answer still applies after the tags it led to were written (implied ones too),
# but not for another vocabulary, another summary, or a tag nobody reviewed.
cached = dict(f, vocabulary_sha="test", summary_sha="s1")
assert tags.reusable(cached, v, "s1", ["No Cooking", "Comedy", "Green Tea", "Tea", "Store Exclusive"])
assert not tags.reusable(cached, v, "s2", ["Comedy"])
assert not tags.reusable(dict(cached, vocabulary_sha="other"), v, "s1", ["Comedy"])
assert not tags.reusable(cached, v, "s1", ["Comedy", "Glasses"])

# load_vocab reads a file and fingerprints it.
with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
    json.dump(VOCAB, fh)
lv = tags.load_vocab(fh.name)
assert lv["version"] == 1 and len(lv["sha"]) == 12
os.remove(fh.name)
print("ok")
