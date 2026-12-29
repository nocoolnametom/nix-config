"""Test of people.py: when a sex counts, and one person given two IDs. Invented people, drawn boxes and
a fake model. Offline. Run: python3 -I pkgs/build-cbz-summary/people.test.py  (needs Pillow)
"""
import http.server
import io
import json
import os
import sys
import tempfile
import threading
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from PIL import Image  # noqa: E402

import people  # noqa: E402
import screenplay  # noqa: E402


def person(look, *reports):
    p = {"look": people.clean_look(look)}
    people.note_look(p, look)
    for sex, by, why in reports:
        people.note_sex(p, sex, by, why)
    return p


def test_a_sex_needs_a_reason():
    # Hair, build and clothes are no reason, wherever the guess is written.
    guess = person("short spiky dark hair, average build, male, work uniform", ("male", "body", "short hair, slim build"))
    assert guess == {"look": "short spiky dark hair, average build"}, guess
    assert people.settle_sex(guess) == (None, None) and people.described(guess) == guess["look"]
    # The body is, also inside a look, and it outweighs words and later guesses.
    shown = person("short dark hair, athletic build, large bust", ("male", "words", "he's late"), ("male", "words", "him?"))
    assert people.settle_sex(shown) == ("female", "body") and people.described(shown).startswith("female, short dark hair")
    assert people.settle_sex(person("gray hair", ("male", "words", "my brother"))) == ("male", "words")
    # Reports that disagree settle nothing; a clear majority does.
    mixed = [("male", "words", "him"), ("female", "words", "her")]
    assert people.settle_sex(person("gray hair", *mixed)) == (None, None)
    assert people.settle_sex(person("gray hair", *mixed, ("male", "words", "mister"))) == ("male", "words")
    assert people.settle_sex(person("x", ("male", "hair", "spiky"), ("neither", "body", "?"), (None, None, None))) == (None, None)
    for look, want in (("Male guest at a party", "guest at a party"), ("young woman; blonde bob; blue dress", "blonde bob"),
                       ("short hair with an apron, glasses", "short hair with an apron, glasses"),
                       ("", ""), (None, "")):
        assert people.clean_look(look) == want, (look, people.clean_look(look))


def test_who_may_be_one():
    woman, unknown = person("short dark hair, large bust"), person("short spiky dark hair, average build")
    he = person("short dark hair", ("male", "words", "he"))
    bearded = person("short dark hair, beard")
    assert people.may_be_one(woman, unknown) and people.may_be_one(woman, he) and people.may_be_one(unknown, he)
    for a, b in ((woman, bearded),                                    # the body says otherwise
                 (woman, person("short blonde hair")),                # another hair color
                 (woman, person("long dark hair")),                   # another length
                 (person("dark hair in a bun, large bust"), person("dark hair, ponytail")),
                 (woman, person("short dark hair, small bust")),      # the same sex: not this question
                 (woman, person("glasses"))):                         # nothing in common to go on
        assert not people.may_be_one(a, b), (a, b)
    assert people.may_be_one(woman, person("shoulder-length dark hair"))
    # Never two who share a panel; the closest pages come first.
    cast = {"C1": woman, "C2": unknown, "C3": he, "C4": person("dark hair")}
    pages = [{"page": str(n), "panels": [{"characters": ids}]} for n, ids in
             enumerate((["C1", "C4"], ["C2"], ["C1"], ["C2", "C3"], ["C4"], ["C4"], ["C4"]))]
    got = people.suspects(pages, cast)
    assert ("C1", "C4") not in got and ("C2", "C3") not in got and got[0] == ("C1", "C2"), got


SAME = {"value": True}
CALLS = []


class Fake(http.server.BaseHTTPRequestHandler):
    """Page 1: C1 with a bust. Page 2: the same one, read as a new "male" C2, who gives a name."""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        content = body["messages"][-1]["content"]
        text = content if isinstance(content, str) else content[0]["text"]
        CALLS.append(text)
        if "Two pictures" in text:
            assert len(content) == 3
            out = json.dumps({"same": SAME["value"], "shares": "spiky fringe", "differs": "nothing"})
        elif "SAME person" in text:
            out = '{"merges": []}'
        elif "in order: 001" in text:
            out = ("=PAGE 001 story\nPEOPLE A=C1\nPANEL shop | C1\nC1 waves.\n- C1 speech: Hello!\n=CAST C1 | short dark hair, "
                   "athletic build | clerk\n=SEX C1 | female | body | a large bust\n=STORY C1 opens the shop.")
        else:
            out = ("=PAGE 002 story\nPEOPLE A=C2\nPANEL shop | C2\nC2 sits.\n- C2 speech: I'm Rei.\n"
                   "NAME self_intro Rei who=C2 by=C2 | I'm Rei.\n=CAST C2 | short spiky dark hair, average build, male, work uniform | "
                   "clerk\n=SEX C2 | male | body | short hair and a work uniform\n=STORY C2 rests.")
        data = json.dumps({"choices": [{"message": {"content": out}}], "usage": {}}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def read(tmp, url, name, boxes=((10, 10, 60, 90),)):
    cbz, magi, out = (os.path.join(tmp, name + x) for x in (".cbz", ".magi.json", ".work"))
    buf = io.BytesIO()
    Image.new("RGB", (100, 140), "white").save(buf, "PNG")
    with zipfile.ZipFile(cbz, "w") as z:
        for n in ("001.png", "002.png"):
            z.writestr(n, buf.getvalue())
    rec = {"detections": {"characters": [list(b) for b in boxes], "character_cluster_labels": list(range(len(boxes))),
                          "texts": [], "text_character_associations": []}, "ocr": {}}
    with open(magi, "w") as f:
        json.dump([dict(rec, page=p) for p in ("001", "002")], f)
    screenplay.main([cbz, "--out", out, "--url", url, "--model", "m", "--magi", magi, "--no-synopsis",
                     "--pages-per-call", "1"])
    with open(os.path.join(out, "summary.json")) as f, open(os.path.join(out, "names.json")) as g:
        return json.load(f), json.load(g)


def test_reading_a_book(tmp, url):
    summary, report = read(tmp, url, "one")
    # The second page is told what is known, and the first look had no sex written into it.
    assert any("- C1: female, short dark hair, athletic build" in c for c in CALLS), CALLS
    cast = summary["cast"]
    assert list(cast) == ["C1"] and cast["C1"]["name"].casefold() == "rei", cast
    assert cast["C1"]["sex"] == "female" and cast["C1"]["look"] == "female, short dark hair, athletic build", cast
    assert "sex_seen" not in cast["C1"] and [r["sex"] for r in report["sex_seen"]["C1"]] == ["female"], report["sex_seen"]
    assert [m["applied"] for m in report["merges"]] == [True] and sum("Two pictures" in c for c in CALLS) == 2
    with open(os.path.join(tmp, "one.work", "pages.jsonl")) as f:
        assert [json.loads(line)["people"] for line in f] == [{"A": "C1"}, {"A": "C1"}]
    # The pictures say otherwise: they stay apart, and neither look claims "male".
    SAME["value"] = False
    summary, report = read(tmp, url, "two")
    assert sorted(summary["cast"]) == ["C1", "C2"] and "male" not in summary["cast"]["C2"]["look"].split(", ")
    assert "sex" not in summary["cast"]["C2"] and [m["applied"] for m in report["merges"]] == [False]
    # Someone else inside the box: no clear picture, so nothing is compared or merged.
    SAME["value"] = True
    before = len(CALLS)
    summary, report = read(tmp, url, "three", boxes=((10, 10, 60, 90), (12, 12, 62, 92)))
    assert len(summary["cast"]) == 2 and "no clear picture" in report["merges"][0]["why_not"], report["merges"]
    assert not any("Two pictures" in c for c in CALLS[before:])


def test_one_no_is_enough():
    said = iter([True, False])
    im = [Image.new("RGB", (40, 80))]

    def chat(messages, n):
        return json.dumps({"same": next(said), "differs": "fringe"}), {}, 0
    assert people.compare(chat, im, im) == (False, "fringe")

    def down(messages, n):
        raise ConnectionError("gone")
    assert people.compare(down, im, im)[0] is False
    assert people.compare(lambda m, n: ("[1]", {}, 0), im, im)[0] is False


test_a_sex_needs_a_reason()
test_who_may_be_one()
test_one_no_is_enough()
server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=server.serve_forever, daemon=True).start()
with tempfile.TemporaryDirectory(prefix="people-test-") as folder:
    test_reading_a_book(folder, f"http://127.0.0.1:{server.server_port}/v1")
server.shutdown()
print("ok")
