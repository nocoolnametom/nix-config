"""Unit tests for screenplay.py: the compact answer parser and character naming.

Run (offline, needs only Python 3 and Pillow):
  nix shell --impure --expr "(import <nixpkgs> {}).python3.withPackages (p: [ p.pillow ])" -c python3 -I pkgs/build-cbz-summary/screenplay.test.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from PIL import Image  # noqa: E402

from screenplay import (annotate, cluster_names, fix_page_labels, name_key, page_label, parse_compact,  # noqa: E402
                        resolve_names, scrub_ids)
import screenplay  # noqa: E402

# ---------- compact answer parser ----------
ans = """```
=PAGE 07 story
CHAPTER The First Day
PEOPLE A=C1 B=C2
PANEL kitchen, morning | C1 C2
C1 holds up a jar
while C2 coughs.
T1 C1 shout: THIS IS SO YUMMY, HANAKO!
T2 C2? speech: ...huh? Wait: what?
- NARRATION narration: Later that day
SFX ゴホッ (goho: cough) / THUD
T3 SFX: Squeeze
T4 NARRATION sfx: Twitch
NAME addressed HANAKO who=C2 by=C1 | THIS IS SO YUMMY, HANAKO!
NAME credit Example no Taro-kun who=- by=-
=PAGE 08 credits
PANEL page text |
- UNKNOWN sign: END
=CAST C2 | short dark hair, slim | childhood friend
=STORY C2 pranks C1 with a fake label.
```"""
d = parse_compact(ans)
p7, p8 = d["pages"]
assert p7["page"] == "07" and p7["chapter_title"] == "The First Day" and p7["people"] == {"A": "C1", "B": "C2"}
pan = p7["panels"][0]
assert pan["characters"] == ["C1", "C2"] and pan["description"] == "C1 holds up a jar while C2 coughs.", pan
assert [x["speaker"] for x in pan["dialogue"]] == ["C1", "C2?", "NARRATION"], pan["dialogue"]
assert pan["dialogue"][1]["text"] == "...huh? Wait: what?" and pan["dialogue"][2]["t"] is None
assert pan["sfx"] == ["ゴホッ (goho: cough)", "THUD", "Squeeze", "Twitch"], pan["sfx"]
assert all("Squeeze" not in d["text"] for d in pan["dialogue"])
ne = p7["name_evidence"]
assert ne[0] == {"kind": "addressed", "name": "HANAKO", "who": "C2", "speaker": "C1", "quote": "THIS IS SO YUMMY, HANAKO!"}, ne
assert ne[1]["kind"] == "credit" and ne[1]["name"] == "Example no Taro-kun" and ne[1]["who"] is None
assert p8["kind"] == "credits" and p8["panels"][0]["dialogue"][0]["text"] == "END"
assert d["cast_updates"] == [{"id": "C2", "look": "short dark hair, slim", "role": "childhood friend"}]
assert d["story_so_far"].startswith("C2 pranks")
# Labels with spaces (most file names) stay whole, and the kind is the last word: the parser used to
# split on spaces, so "[Example Q Circle] ... - 001" was page "[Example" of kind "Q".
d = parse_compact("""=PAGE [Example Q Circle] Sample Book 1.1 - 001 (x3200) cover
PANEL page text |
- UNKNOWN sign: Sample Book
=PAGE [Example Q Circle] Sample Book 1.1 - 002 (x3200)
PANEL room | C1
C1 waves.
=PAGE story
PANEL room | C1
C1 sits.""")
assert [(p["page"], p["kind"]) for p in d["pages"]] == [
    ("[Example Q Circle] Sample Book 1.1 - 001 (x3200)", "cover"),
    ("[Example Q Circle] Sample Book 1.1 - 002 (x3200)", "story"), ("?", "story")], d["pages"]
# A label the answer garbled takes the label of the page sent in its place; a right one is kept.
sent = ["[Example Q Circle] Sample Book 1.1 - 001 (x3200)", "[Example Q Circle] Sample Book 1.1 - 002 (x3200)",
        "[Example Q Circle] Sample Book 1.1 - 003 (x3200)"]
got = fix_page_labels([{"page": "[Example"}, {"page": sent[1]}, {"page": "?"}, {"page": "extra"}], sent)
assert [p["page"] for p in got] == [sent[0], sent[1], sent[2], "extra"], got
# A label given twice: with a sent page missing, the second is that page; with more pages than
# were sent, it is one page split in two and is merged into the first.
got = fix_page_labels([{"page": sent[0], "panels": [1]}, {"page": sent[0], "panels": [2]}], sent[:2])
assert [(p["page"], p["panels"]) for p in got] == [(sent[0], [1]), (sent[1], [2])], got
got = fix_page_labels([{"page": sent[0], "panels": [1], "people": {"A": "C1"}},
                       {"page": sent[0], "panels": [2], "people": {"A": "C9", "B": "C2"}},
                       {"page": sent[1], "panels": [3]}], sent[:2])
assert [(p["page"], p["panels"]) for p in got] == [(sent[0], [1, 2]), (sent[1], [3])], got
assert got[0]["people"] == {"A": "C1", "B": "C2"}, got[0]
try:
    parse_compact("I can't help with that.")
    raise SystemExit("refusal should not parse")
except ValueError:
    pass
# Labels written without a speaker are still text lines, not description.
d = parse_compact("""=PAGE 03 story
PANEL kitchen | C1
C1 holds up a jar.
T7 sign: CHOPSTICKS (RECYCLED BAMBOO)
T8 narration: Two tablespoons of soy sauce
T9 C1 speech: Done!""")
pan = d["pages"][0]["panels"][0]
assert [(x["speaker"], x["type"], x["text"]) for x in pan["dialogue"]] == [
    ("NARRATION", "sign", "CHOPSTICKS (RECYCLED BAMBOO)"), ("NARRATION", "narration", "Two tablespoons of soy sauce"),
    ("C1", "speech", "Done!")], pan["dialogue"]
assert pan["description"] == "C1 holds up a jar.", pan["description"]

# A panel with nobody in it is written "| -": no character named "-".
d = parse_compact("""=PAGE 04 story
PANEL empty street | -
Rain falls on an empty street.""")
assert d["pages"][0]["panels"][0]["characters"] == [], d["pages"][0]["panels"][0]

# ---------- character names ----------
c = cluster_names(["EDWARD ELRIC", "ALPHONSE ELRIC", "EDWARD", "ALPHONSE", "ELRIC", "MORI EMI", "EMI", "MORI",
                   "ENDO TOMOYA", "TOMO", "ED"])
assert c["EDWARD"] == "EDWARD ELRIC" and c["ALPHONSE"] == "ALPHONSE ELRIC", c
assert c["EDWARD ELRIC"] != c["ALPHONSE ELRIC"], c
assert c["ELRIC"] is None, c
assert c["EMI"] == c["MORI"] == "MORI EMI", c
assert c["TOMO"] == "ENDO TOMOYA", c
assert name_key("Al-phonse Elric") == "ALPHONSE ELRIC" and name_key("Tomoya-kun") == "TOMOYA", name_key("Tomoya-kun")
assert name_key("Hanako-neeeee!") == "HANAKO", name_key("Hanako-neeeee!")
assert name_key("Hanako-nee") == "HANAKO"
assert name_key("HANAKO- NEE'S") == "HANAKO", name_key("HANAKO- NEE'S")
assert name_key("Shiori's") == "SHIORI"


def _named(*rows):
    """Names from evidence rows (kind, name, who, speaker), all on one page."""
    page = {"page": "1", "panels": [], "name_evidence": [
        {"kind": k, "name": n, "who": w, "speaker": by, "quote": n} for k, n, w, by in rows]}
    return screenplay.resolve_names([page])[0]


# A heading with a name in it is that person, when another line calls the same person so.
got = _named(("name_card", "Hanako Mori's Quiet Day", "C1", None), ("addressed", "Hanako", "C1", "C2"))
assert got == {"C1": "HANAKO MORI"}, got
# "Hanako's Mom" is someone else, and does not take Hanako's own lines.
got = _named(("introduced", "Hanako's Mom", "C2", "C3"), ("addressed", "Hanako", "C1", "C3"),
             ("addressed", "Hanako", "C1", "C3"))
assert got == {"C1": "HANAKO", "C2": "HANAKO'S MOM"}, got
got = _named(("introduced", "Hanako's mother Emi Mori", "C2", "C3"))
assert got == {"C2": "EMI MORI"}, got
# What someone in the family is called by names nobody; with a name after it, it does.
got = _named(("addressed", "Daddy", "C1", "C2"), ("addressed", "Big Bro", "C3", "C2"), ("addressed", "Big Bro Kenta", "C4", "C2"))
assert got == {"C4": "BIG BRO KENTA"}, got

# An author credit filed as self_intro with no speaker must not name C1.
ev = lambda kind, name, who, by: {"kind": kind, "name": name, "who": who, "speaker": by, "quote": ""}
pages = [{"page": "01", "name_evidence": [ev("self_intro", "YAMAMOTO JIRO", "C1", None),
                                          ev("addressed", "HANAKO-NEE", "C1", "C2"),
                                          ev("addressed", "TARO", "C2", "C1")]},
         {"page": "03", "name_evidence": [ev("addressed", "HANAKO-NEE", "C1", "C2")]}]
assigned, _ = resolve_names(pages)
assert assigned == {"C1": "HANAKO", "C2": "TARO"}, assigned
# A real self-introduction (the speaker is the person named) keeps its weight.
assigned, _ = resolve_names([{"page": "01", "name_evidence": [ev("self_intro", "MORI", "C1", "C1")]}])
assert assigned == {"C1": "MORI"}, assigned

# A cry of "Yamada Hanako!" filed as the crier's name card is not a card: she keeps her name, he
# keeps his. The line can be on the next page, since pages are read a few at a time.
line = lambda type_, text: [{"dialogue": [{"speaker": "NARRATION", "type": type_, "text": text}]}]
card = dict(ev("name_card", "YAMADA HANAKO", "C1", None), quote="YAMADA HANAKO!")
calls = [ev("addressed", "HANAKO", "C2", "C1"), ev("addressed", "HANAKO", "C2", "C3"),
         ev("addressed", "MORI", "C1", "C2"), ev("addressed", "MORI", "C1", "C3")]
for where in (0, 1):
    book = [{"page": "1", "name_evidence": [card], "panels": []}, {"page": "2", "name_evidence": calls, "panels": []}]
    book[where]["panels"] = line("thought", "Yamada Hanako!")
    assigned, report = resolve_names(book)
    assert assigned == {"C1": "MORI", "C2": "YAMADA HANAKO"} and not report["locked"], (where, assigned)
# A printed card still outweighs everything, also when someone reads it aloud, or its text was not transcribed.
for panels in (line("sign", "YAMADA HANAKO"), line("sign", "YAMADA HANAKO") + line("speech", "Yamada Hanako!"), []):
    assigned, report = resolve_names([{"page": "1", "name_evidence": [card, *calls], "panels": panels}])
    assert report["locked"] == {"C1": "YAMADA HANAKO"}, (panels, report["locked"])

# Titles and pet names name nobody; a name beside a title does.
assigned, _ = resolve_names([{"page": "1", "name_evidence": [ev("addressed", "MOM", "C1", "C2"), ev("addressed", "MOM", "C1", "C2"),
                                                            ev("addressed", "HONEY", "C2", "C1"), ev("addressed", "MORI", "C3", "C1")]}])
assert assigned == {"C3": "MORI"}, assigned

# One line is not enough when other lines give the same person a name that is also someone else's.
mixed = [ev("addressed", "TARO", "C1", "C2"), ev("addressed", "MORI", "C1", "C3"), ev("mentioned", "MORI", "C2", None)]
assigned, report = resolve_names([{"page": "1", "name_evidence": mixed}])
assert "C1" not in assigned and "C1 = TARO" in report["held"], (assigned, report["held"])
# A second line settles it, and so does an introduction.
for more in (ev("addressed", "TARO", "C1", "C3"), ev("self_intro", "TARO", "C1", "C1")):
    assert resolve_names([{"page": "1", "name_evidence": [*mixed, more]}])[0]["C1"] == "TARO", more

# But not a name with a clear owner: the stray line that gives it to someone else was misread.
owned = [ev("addressed", "TARO", "C1", "C2"), ev("mentioned", "MORI", "C1", "C2"), *[ev("addressed", "MORI", "C3", "C2")] * 3]
assert resolve_names([{"page": "1", "name_evidence": owned}])[0] == {"C1": "TARO", "C3": "MORI"}

# Nor a name the person says: it is someone else's, and the reader took the speaker for the listener.
said = [ev("addressed", "TARO", "C1", "C2"), ev("addressed", "MORI", "C1", "C1"), ev("mentioned", "MORI", "C2", None)]
assigned, report = resolve_names([{"page": "1", "name_evidence": said}])
assert assigned.get("C1") == "TARO" and not report["held"], (assigned, report["held"])

# Resolved names are display-cased, but the original dialogue and evidence remain verbatim.
old_pages = [{"panels": [{"characters": ["AKIRA", "C2 (short hair)"],
                          "description": "AKIRA greets C2.",
                          "dialogue": [{"speaker": "AKIRA", "speaker_id": "C1", "text": "HI, AKIRA!"}]}],
              "name_evidence": [{"name": "AKIRA", "quote": "HI, AKIRA!"}]}]
old_cast = {"C1": {"name": "AKIRA", "role": "AKIRA is C2's friend"},
            "C2": {"name": None, "look": "short hair"}}
new_pages, new_cast = screenplay.display_names(old_pages, old_cast)
assert new_cast["C1"]["name"] == "Akira"
assert new_pages[0]["panels"][0]["description"] == "Akira greets C2."
assert new_pages[0]["panels"][0]["dialogue"][0]["speaker"] == "Akira"
assert new_pages[0]["panels"][0]["dialogue"][0]["text"] == "HI, AKIRA!"
assert new_pages[0]["name_evidence"] == old_pages[0]["name_evidence"]

# ---------- annotate ----------
# Magi sometimes returns boxes with their corners swapped; drawing must not fail.
rec = {"detections": {"characters": [[80, 90, 20, 10]], "character_cluster_labels": [0],
                      "texts": [[50, 60, 10, 70]], "is_essential_text": [True]},
       "ocr": {"ocr_texts": ["HI"]}}
im = annotate(Image.new("RGB", (100, 100), "white"), rec)
assert im.getpixel((20, 50)) != (255, 255, 255), "person box not drawn"

# ---------- scrub_ids ----------
# A synopsis must not show appearance IDs to readers; one rewrite call replaces them.
cast = {"C1": {"look": "short orange hair, apron"}, "C2": {"name": "MORI", "role": "customer"}}
asked = []
def fake(answer):
    def call(prompt, max_tokens, what):
        asked.append(prompt)
        return answer, 1.5
    return call
text, dt = scrub_ids("C1 serves MORI a drink.", cast, fake({"text": "The waitress serves MORI a drink."}))
assert text == "The waitress serves MORI a drink." and dt == 1.5, (text, dt)
assert "C1: short orange hair, apron" in asked[0], asked[0]
# No IDs: no call.
asked.clear()
assert scrub_ids("MORI drinks.", cast, fake({"text": "x"})) == ("MORI drinks.", 0.0) and not asked
# A rewrite that still has IDs, or is empty, is not used.
assert scrub_ids("C1 waves.", cast, fake({"text": "C1 waves happily."}))[0] == "C1 waves."
assert scrub_ids("C1 waves.", cast, fake({"text": ""}))[0] == "C1 waves."
# Page labels keep dots before the extension: every page of "Vol 1.1 - NNN.png" is its own page.
assert page_label("[A] Vol 1.1 - 002 (x3200) [B].png") == "[A] Vol 1.1 - 002 (x3200) [B]"
assert page_label("ch1/001.png") == "001" and page_label("x/a.b.webp") == "a.b"
assert len({page_label(f"Vol 1.1 - {k:03d}.png") for k in range(1, 4)}) == 3

# ---------- an unreachable model server stops the book (exit 75), it doesn't finish it ----------
# Before 2026-12-20 four failed requests wrote the pages as "unparsed" and the book was finished
# with holes; cbz-summary-batch keeps a book queued on 75 and a later --resume redoes the pages.
import http.server, io, json, socket, tempfile, threading, time, zipfile  # noqa: E401,E402
import screenplay  # noqa: E402

def tiny_cbz(path):
    buf = io.BytesIO()
    Image.new("RGB", (64, 96), "white").save(buf, "PNG")
    with zipfile.ZipFile(path, "w") as z:
        for n in ("001.png", "002.png"):
            z.writestr(n, buf.getvalue())

def run_book(url, out):
    cbz = os.path.join(out, "book.cbz")
    tiny_cbz(cbz)
    try:
        screenplay.main([cbz, "--out", os.path.join(out, "w"), "--url", url, "--model", "m",
                         "--no-synopsis", "--no-merge"])
        return 0
    except SystemExit as e:
        return e.code

def raw_pages(out):
    with open(os.path.join(out, "w", "pages.raw.jsonl")) as f:
        return [json.loads(line) for line in f]

real_sleep, time.sleep = time.sleep, lambda s: None  # the retries wait minutes
try:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    closed_port = sock.getsockname()[1]
    sock.close()  # nothing listens there: every request is refused
    with tempfile.TemporaryDirectory() as out:
        code = run_book(f"http://127.0.0.1:{closed_port}/api/v1", out)
        assert code == 75, f"exit {code!r}, pages {raw_pages(out)}"
        assert not any(p.get("error") for p in raw_pages(out)), raw_pages(out)

    # A server that answers, but never usefully, still records the pages as failed and goes on.
    class Garbage(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps({"choices": [{"message": {"content": "no idea"}}], "usage": {}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), Garbage)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory() as out:
        code = run_book(f"http://127.0.0.1:{srv.server_address[1]}/api/v1", out)
        srv.shutdown()
        assert code in (0, None), code
        assert all(p.get("error") for p in raw_pages(out)), raw_pages(out)
finally:
    time.sleep = real_sleep

# A connection that waits for an answer is probed, so a dead one is noticed.
listener = socket.create_server(("127.0.0.1", 0))
conn = screenplay._KeepAliveConnection("127.0.0.1", listener.getsockname()[1])
conn.connect()
assert conn.sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) and "_KeepAliveHandler" in screenplay.chat.__code__.co_names
conn.close()
listener.close()
print("ok")
