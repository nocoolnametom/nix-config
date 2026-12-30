"""Link a person whose name is never printed to the same person in another chapter, by whom they are
with and by picture.

In a story about two people, a chapter often prints one name only. Pictures alone link strangers (3
of 24 pairs in a test), so three things have to agree here: in both chapters the person shares most
panels with the same, already linked, partner; the pages show the same sex; and the model finds the
head crops of the registry to be one person, with the pictures in both orders. The reader's words for
the hair are not used: they come from one panel and are sometimes the other person's, and the
pictures show it. When people with two names pass, nobody is linked.
"""
import hashlib
import os

import people
import screenplay
import series_cast

MIN_LINES = 5      # of the person, in each chapter
MIN_SHARED = 5     # panels with the partner, in each chapter
MAX_CHOICES = 3    # people of other chapters to compare one person with

HEADS_PROMPT = people.SAME_PROMPT.replace(
    "Each shows one tracked person in one to three views, side by side. The\nperson may have been given two numbers by mistake. ",
    "Each shows the head of one person in one to three views, side by side. The\npictures are from two chapters. ")


def _partners(summary):
    """{ID: the main person it shares most panels with}, when they share enough of them."""
    pages, together = summary.get("pages") or [], {}
    lines = screenplay.line_counts(pages)
    main = {cid for cid, n in lines.items() if n >= MIN_LINES}
    for page in pages:
        for pan in page.get("panels") or []:
            ids = {screenplay.base_id(c) for c in pan.get("character_ids") or []}
            ids |= {screenplay.base_id(d.get("speaker_id") or "") for d in pan.get("dialogue") or []}
            for a in ids & main:
                for b in ids & main - {a}:
                    together.setdefault(a, {}).setdefault(b, 0)
                    together[a][b] += 1
    out = {}
    for a, with_ in together.items():
        best = max(with_, key=lambda b: (with_[b], b))
        if with_[best] >= MIN_SHARED and all(n * 2 <= with_[best] for b, n in with_.items() if b != best):
            out[a] = best
    return out


def _images(folder, person):
    from PIL import Image
    out = []
    for rel in (person.get("crops") or [])[:3]:
        try:
            with Image.open(os.path.join(folder, series_cast.SERIES_DIR, rel)) as im:
                out.append(im.convert("RGB"))
        except OSError:
            continue
    return out


def same_sex(person, other):
    return bool(person.get("sex_shown_by") and other.get("sex_shown_by") and person.get("sex") == other.get("sex"))


def alike(person, other):
    """Whether two IDs of one chapter can be one person: the same shown sex, and hair that does not clash."""
    if not same_sex(person, other):
        return False
    a, b = person.get("look"), other.get("look")
    la, lb = people._length(a), people._length(b)
    return not series_cast.looks_conflict(a, b) and not (la and lb and not la & lb)


def link(folder, doc, chapters, chat):
    """Join series people that are one person. Changes doc's links. Returns [(kept ID, dropped ID)]."""
    asked, joined = doc.setdefault("compared", {}), []
    partners = {source: _partners(summary) for source, summary in chapters.items()}
    raw = {source: s.get("raw_cast") or s.get("cast") or {} for source, s in chapters.items()}
    while True:
        people_by_id = {p["id"]: p for p in doc.get("characters") or []}
        seen = {}  # series ID -> [(book, chapter ID, partner's series ID)]
        for book in doc.get("books") or []:
            linked = book.get("linked") or {}
            for cid, sid in linked.items():
                if book["source"] in chapters:
                    seen.setdefault(sid, []).append((book, cid, linked.get(partners[book["source"]].get(cid))))
        named = {sid for sid, rows in seen.items() if (people_by_id.get(sid) or {}).get("name")
                 or any(((b.get("people") or {}).get(c) or {}).get("name") for b, c, _ in rows)}
        move = None
        for sid, rows in sorted(seen.items(), key=lambda kv: int(kv[0][1:])):
            if sid in named or sid not in people_by_id:
                continue
            here = {book["source"] for book, _, _ in rows}
            choices = []
            for other, rows2 in seen.items():
                if other == sid or other not in people_by_id or here & {b["source"] for b, _, _ in rows2}:
                    continue
                pairs = [(raw[b["source"]].get(c) or {}, raw[b2["source"]].get(c2) or {})
                         for b, c, with_ in rows for b2, c2, with2 in rows2
                         if with_ and with_ == with2 and (b.get("author") or "") == (b2.get("author") or "")]
                # Every reading of the two has to allow it, not only the best pair.
                if pairs and all(same_sex(x, y) for x, y in pairs):
                    choices.append(other)
            if not choices or len(choices) > MAX_CHOICES:
                continue
            mine, same = _images(folder, people_by_id[sid]), []
            for other in choices:
                theirs = _images(folder, people_by_id[other])
                if not mine or not theirs:
                    continue
                key = hashlib.sha1(HEADS_PROMPT.encode() + b"".join(sorted(
                    b"".join(im.tobytes() for im in images) for images in (mine, theirs)))).hexdigest()[:12]
                if key not in asked:
                    found, why = people.compare(chat, mine, theirs, HEADS_PROMPT)
                    if why.startswith("not compared"):
                        continue  # no answer is not an answer: ask again another time
                    asked[key] = found
                if asked[key]:
                    same.append(other)
            # Several fit when he has no name in those chapters either. With two names, or both in
            # one chapter, they are two people and it is not known which one he is.
            sources = [b["source"] for other in same for b, _, _ in seen[other]]
            if same and len(named & set(same)) <= 1 and len(sources) == len(set(sources)):
                move = (min(same, key=lambda s: (s not in named, int(s[1:]))), sid)
                break
        if not move:
            if not asked:
                del doc["compared"]
            return joined
        keep, drop = move
        for book in doc["books"]:
            book["linked"] = {cid: keep if s == drop else s for cid, s in (book.get("linked") or {}).items()}
        joined.append(move)


def share_names(doc):
    """Give the name of a person to the chapters that are linked to it without one. Changes doc's chapter
    records. Returns {source: {chapter ID: name}}."""
    rows, out = {}, {}
    for book in doc.get("books") or []:
        for cid, sid in (book.get("linked") or {}).items():
            person = (book.get("people") or {}).get(cid)
            if person is not None:
                rows.setdefault(sid, []).append((book["source"], cid, person))
    for group in rows.values():
        names = [p["name"] for _, _, p in group if p.get("name")]
        if not names or len(names) == len(group):
            continue
        best = max(names, key=lambda n: (len(screenplay.name_key(n).split()), names.count(n)))
        if not all(series_cast._names_compatible(best, n) for n in names):
            continue
        for source, cid, person in group:
            if not person.get("name"):
                person["name"] = screenplay.reader_name(best)
                out.setdefault(source, {})[cid] = person["name"]
    return out
