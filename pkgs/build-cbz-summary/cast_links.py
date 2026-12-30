"""The second pass of --series-cast: once a directory is read, go back over its whole cast.

The first pass links a chapter to the earlier ones by name, so it cannot use a name that is
only printed later. This pass reads the saved screenplays (never a page). First the names
themselves are settled from all chapters together (cast_volume.py). Then for each chapter it
asks the text model, twice, with the people listed both ways round, what each person is called:
real names, nicknames, pet names, titles and insults, and by whom. An answer counts only when
both agree on the person and a line of the chapter has the word. Then, in code,
  1. a person still without a name gets a real name or nickname found that way, if it does not
     belong to someone else there, and is linked to the person who has it in other chapters;
  2. a short name is joined to the one longer name it belongs to, when the chapters themselves
     call that person by both ("Hana" and "Yamada Hana");
  3. a person whose name is never printed is linked by partner and picture (cast_partners.py).
A pet name, title or insult never names or links anyone: anybody can be called that. It is kept
because it shows how two people stand to each other. What is not certain is left for review.

Series IDs stay as they are. A recovered name is marked, so a rebuild starts without it. The
answers are kept in the registry; a chapter is asked about again only when it changes.
"""
import hashlib
import json
import os
import re
import sys
import zipfile

import cast_partners
import cast_volume
import people
import screenplay
import series_cast
import sidecar

MIN_LINES = 5
MAX_TEXT = 60000
REAL = ("full", "family", "given")
KINDS = (*REAL, "nickname", "pet", "title", "insult")
TITLES, PETS = screenplay.TITLES, screenplay.PETS

SYSTEM = "You identify characters in a comic from its dialogue. You reply with JSON only."

PROMPT = """Below is the dialogue of one comic chapter. Each line starts with the ID of the person who says it
("?" when that is not known, or for captions, notes and letters).

People in this chapter:
{people}

Dialogue:
{text}

List every name, nickname, pet name, title or insult that a line uses for a person, whether they are spoken to,
spoken about, or name themselves. One entry for each different word used for each person.
- "called": the word or words exactly as the line has them, without -san, -kun and the like
- "kind": "family", "given" or "full" for a real name; "nickname" for a short or playful form of a name; "pet" for
  darling, honey and the like; "title" for sensei, boss, senpai, editor and the like; "insult"
- "who": the ID of the person meant, or "none" if they are not in the list or the dialogue does not settle it.
  A person who has a name can also be called by another one: a family name, a given name, a nickname. So look
  at every line that uses the word and at what is said about that person (what they do, whom they are with),
  not only at who speaks next. The one who says it is usually not the one meant.
- "quote": one line that shows it, copied exactly
Reply with this JSON only: {{"names": [{{"called": "...", "kind": "...", "who": "...", "quote": "..."}}]}}"""


def _words(text):
    return re.findall(r"[a-z0-9]+", (text or "").casefold())


def _flat(text):
    return " ".join(_words(text))


def chapter_lines(summary):
    """[(speaker ID or None, text)] in reading order, without sound effects."""
    out = []
    for page in summary.get("pages") or []:
        for pan in page.get("panels") or []:
            for line in pan.get("dialogue") or []:
                if line.get("text") and (line.get("type") or "").casefold() != "sfx":
                    out.append((screenplay.base_id(line.get("speaker_id") or line.get("speaker")), line["text"]))
    return out


def load_chapters(folder):
    """{source: summary} of the finished chapters in folder that are not flagged."""
    sp = os.path.join(folder, sidecar.SCREENPLAY_DIR)
    out = {}
    for name in sorted(os.listdir(sp) if os.path.isdir(sp) else [], key=series_cast._natural_name):
        if not name.endswith(".json") or name.startswith("."):
            continue
        try:
            with open(os.path.join(sp, name)) as f:
                summary = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(summary, dict) and series_cast.not_flagged(summary):
            out[summary.get("source") or os.path.splitext(name)[0] + ".cbz"] = summary
    return out


def called(summary, cid):
    """The name keys this chapter's own evidence uses for cid."""
    out = set()
    for page in summary.get("pages") or []:
        for row in page.get("name_evidence") or []:
            if (screenplay.base_id(row.get("who")) == cid and row.get("kind") in
                    ("name_card", "introduced", "self_intro", "addressed")
                    and not (row.get("kind") == "addressed" and screenplay.base_id(row.get("speaker")) == cid)):
                key = screenplay.name_key(row.get("name"))
                if key:
                    out.add(key)
    return out


def _groups(doc):
    """{series ID: [(book, chapter ID, chapter's record of that person)]}"""
    out = {}
    for book in doc.get("books") or []:
        for cid, sid in (book.get("linked") or {}).items():
            out.setdefault(sid, []).append((book, cid, (book.get("people") or {}).get(cid) or {}))
    return out


def _keys(rows):
    return {screenplay.name_key(info.get("name")) for _, _, info in rows if info.get("name")} - {""}


def _authors(rows):
    return {book.get("author") or "" for book, _, _ in rows}


def _conflict(a, b):
    return any(series_cast.clear_conflict(people.look_to_compare(x), people.look_to_compare(y))
               or {people.hair_tone(x), people.hair_tone(y)} == {"dark", "light"}
               for _, _, x in a for _, _, y in b)


def _same_hair(a, b):
    """True when the pictures clearly show the same tone of hair in both."""
    return any(people.hair_tone(x) == people.hair_tone(y) in ("dark", "light") for _, _, x in a for _, _, y in b)


def look_at_pictures(folder, doc, chapters):
    """Record the hair the pictures show (people.look_at_hair) in chapters read before that was kept, when
    the book and its Magiv3 marks are here. Returns how many files changed."""
    n = 0
    for source, summary in chapters.items():
        raw = summary.get("raw_cast") or summary.get("cast") or {}
        cbz = os.path.join(folder, os.path.basename(source))
        if any(isinstance(c, dict) and "hair_seen" in c for c in raw.values()) or not os.path.isfile(cbz):
            continue
        marks = sidecar.load(sidecar.paths(cbz)["magiv"], sidecar.MAGIV_FORMAT, summary.get("book_key"))
        if not marks:
            continue
        magi = {str(r["page"]): r for r in marks["pages"]}
        try:
            people.look_at_hair(cbz, magi, summary.get("pages") or [], raw)
        except (OSError, zipfile.BadZipFile) as e:
            print(f"second pass: {source}: no pictures: {e}", file=sys.stderr)
            continue
        found = {cid: {k: c[k] for k in ("hair_seen", "look") if k in c} for cid, c in raw.items()
                 if isinstance(c, dict) and "hair_seen" in c}
        if not found:
            continue
        books = [b.get("people") or {} for b in doc.get("books") or [] if b.get("source") == source]
        for known in (summary.get("cast") or {}, *books):
            for cid, row in found.items():
                if isinstance(known.get(cid), dict):
                    known[cid].update(row)
        series_cast._write_saved(folder, os.path.join(
            folder, sidecar.SCREENPLAY_DIR, os.path.splitext(os.path.basename(source))[0] + ".json"), summary)
        n += 1
    return n


def join_short_names(doc, chapters):
    """Join a person known by one word to the only longer name with that word, when the short
    one's chapters print the rest of the name too, or the long one's use the short name and both
    looks share a fixed mark or the pictures show the same hair. Returns [(series ID kept, short name, long name)]."""
    joined = []
    while True:
        groups = _groups(doc)
        keys = {sid: _keys(rows) for sid, rows in groups.items()}
        heard = {sid: _called(rows, REAL).union(*(
                    called(chapters.get(b["source"]) or {}, cid) for b, cid, _ in rows))
                 for sid, rows in groups.items()}
        move = None
        for short, names in keys.items():
            if len(names) != 1 or len(next(iter(names)).split()) != 1:
                continue
            word = next(iter(names))
            longer = [sid for sid, ks in keys.items() if sid != short
                      and any(len(k.split()) > 1 and word in k.split() for k in ks)]
            if len(longer) != 1:
                continue
            full = next(k for k in keys[longer[0]] if len(k.split()) > 1 and word in k.split())
            a, b = groups[short], groups[longer[0]]
            both = (set(full.split()) <= {w for k in heard[short] for w in k.split()}
                    or (word in heard[longer[0]] and (_same_hair(a, b) or any(
                        series_cast.looks_agree(x.get("look"), y.get("look")) for _, _, x in a for _, _, y in b))))
            if (both and _authors(a) & _authors(b) and not _conflict(a, b)
                    and not {x["source"] for x, _, _ in a} & {x["source"] for x, _, _ in b}):
                move = (short, longer[0], word, full)
                break
        if not move:
            return joined
        for book in doc["books"]:
            book["linked"] = {cid: (move[1] if sid == move[0] else sid) for cid, sid in book["linked"].items()}
        joined.append(move[1:])


def _look(text):
    """A look without what it says about names: "named Rei" in a look once decided who Rei is."""
    return "; ".join(part.strip() for part in re.split(r"[;.]", text or "")
                     if part.strip() and not re.search(r"\b(?:named|called|names?|nicknamed)\b", part, re.I))


def _rows(answer, people, lines):
    """{(word, chapter ID): row} of the entries of one answer that the chapter supports."""
    out = {}
    for row in (answer.get("names") if isinstance(answer, dict) else None) or []:
        if not isinstance(row, dict):
            continue
        who, kind = screenplay.base_id(row.get("who")), str(row.get("kind") or "").strip().casefold()
        word, quote = str(row.get("called") or "").strip(), _flat(str(row.get("quote") or ""))
        said = [(by, text) for by, text in lines if len(quote) >= 3 and quote in _flat(text)]
        if who not in people or kind not in KINDS or not _words(word) or not said:
            continue
        plain = " ".join(_words(word)).upper()
        key = screenplay.name_key(word)
        real = [w for w in key.split() if w not in screenplay._TITLE_WORDS | TITLES | PETS]
        if kind in REAL + ("nickname",):
            if not real:
                kind = "pet" if set(plain.split()) & PETS else "title"
            else:
                plain = " ".join(real)
        if not set(_words(plain)) <= {w for _, text in said for w in _words(text)}:
            continue
        out[plain, who] = {"name": plain, "kind": kind, "who": who, "quote": said[0][1],
                           "by": list(dict.fromkeys(by for by, _ in said if by))}
    return out


def ask_names(doc, chapters, call):
    """Record in each chapter of doc what its people are called ("called"). Returns the number of
    chapters that could not be asked; they are asked again next time."""
    failed = done = 0
    for book in doc.get("books") or []:
        summary = chapters.get(book["source"])
        people = {cid: p for cid, p in (book.get("people") or {}).items()
                  if int(p.get("lines") or 0) > 1 or (p.get("name") and not p.get("recovered"))}
        if not summary or not people:
            continue
        lines = chapter_lines(summary)
        text = "\n".join(f"{who or '?'}: {t}" for who, t in lines)[:MAX_TEXT]
        listed = [f"- {cid}: " + (screenplay.reader_name(p["name"]) if p.get("name") and not p.get("recovered")
                                  else "no name yet") + f"; {_look(p.get('look')) or '?'}" for cid, p in people.items()]
        sha = hashlib.sha1(PROMPT.format(people="\n".join(listed), text=text).encode()).hexdigest()[:12]
        if book.get("called_sha") == sha:
            continue
        try:
            one, two = (_rows(call(PROMPT.format(people="\n".join(rows), text=text), f"names in {book['source']}"),
                              people, lines) for rows in (listed, listed[::-1]))
        except SystemExit as e:
            if not isinstance(e.code, str):
                raise  # low memory or no model server: stop here
            print(f"second pass: {book['source']}: {e.code}", file=sys.stderr)
            failed += 1
            if failed > 1 and not done:
                raise
            continue
        done += 1
        book["called"] = [dict(row, by=list(dict.fromkeys(row["by"] + two[key]["by"])))
                          for key, row in one.items() if key in two]
        book["called_sha"] = sha
    return failed


def _called(rows, kinds):
    """The names of those kinds that these chapters use for this person, besides the printed ones."""
    return {r["name"] for book, cid, _ in rows for r in book.get("called") or []
            if r["who"] == cid and r["kind"] in kinds}


def recover_names(doc, fits=None):
    """Name the unnamed people with enough lines from what their chapter calls them, and link them.
    Changes doc's chapter records in place. Returns [(source, chapter ID)] named."""
    held = {(c.get("source"), c.get("chapter_id")): c.get("name") for c in doc.get("conflicts") or []
            if str(c.get("reason") or "").startswith("review:")}
    groups, good, review = _groups(doc), [], []
    for book in doc.get("books") or []:
        people, linked = book.get("people") or {}, book.get("linked") or {}
        taken = {}
        for cid, p in people.items():
            for name in {screenplay.name_key(p.get("name"))} | _called([(book, cid, p)], REAL + ("nickname",)):
                if name:
                    taken.setdefault(name, set()).add(cid)
            # What this person is called in other chapters is theirs here too.
            for name in _called(groups.get(linked.get(cid)) or [], REAL) | _keys(groups.get(linked.get(cid)) or []):
                taken.setdefault(name, set()).add(cid)
        for cid, person in people.items():
            if (person.get("name") or int(person.get("lines") or 0) < MIN_LINES
                    or _keys(groups.get(linked.get(cid)) or [])):
                continue
            mine = sorted((r for r in book.get("called") or [] if r["who"] == cid and r["kind"] in KINDS[:4]),
                          key=lambda r: KINDS.index(r["kind"]))
            why = None
            for row in mine:
                name = row["name"]
                if any(owners - {cid} and series_cast._names_compatible(name, other)
                       for other, owners in taken.items()):
                    why = why or (name, "someone else in the chapter has that name")
                elif fits and book["source"] in fits and not fits[book["source"]](cid, name):
                    why = why or (name, "that name is another person's in this directory, or not a man's")
                elif held.get((book["source"], cid)) and series_cast._names_compatible(name, held[book["source"], cid]):
                    why = why or (name, "that name is held for review")
                elif row["by"] == [cid] and not re.search(r"\b(?:i'?m|i am|my name|call me|this is|such as i|name'?s)\b",
                                                          row["quote"], re.I):
                    why = why or (name, "they say the name themselves")
                else:
                    good.append((book, cid, row))
                    why = None
                    break
            if why:
                review.append((book["source"], cid, *why))
    for book, cid, row in good:
        book["people"][cid].update(name=screenplay.reader_name(row["name"]), recovered=row["quote"])
    for book, cid, row in good:
        groups, mine, name = _groups(doc), [(book, cid, book["people"][cid])], row["name"]
        here = set(book["linked"].values())
        near = {sid: rows for sid, rows in groups.items() if sid not in here and _authors(rows) & _authors(mine)}
        # A printed name first; then a real name the other chapters call that person by. A
        # nickname is weaker: the looks have to share a fixed mark as well.
        same = [sid for sid, rows in near.items() if name in _keys(rows)] or [
            sid for sid, rows in near.items() if name in _called(rows, REAL)]
        if row["kind"] == "nickname":
            same = [sid for sid in same if any(series_cast.looks_agree(i.get("look"), mine[0][2].get("look"))
                                               for _, _, i in near[sid])]
        fits = [sid for sid in same if not _conflict(near[sid], mine)]
        if len(fits) == 1:
            book["linked"][cid] = fits[0]
        elif same:
            review.append((book["source"], cid, name, "more than one person has that name" if fits else "look"))
    doc["conflicts"] = [c for c in doc.get("conflicts") or []
                        if not str(c.get("reason") or "").startswith("second pass:")]
    doc["conflicts"] += [{"source": s, "chapter_id": c, "series_id": None, "name": n, "reason": f"second pass: {w}"}
                         for s, c, n, w in review]
    return [(book["source"], cid) for book, cid, _ in good]


def settle_names(doc, chapters):
    """Correct the chapters' names by what all of them show, and the series IDs with them. Returns
    {source: {chapter ID: new name or None}}."""
    out = {}
    changes = cast_volume.changes(chapters)
    for book in doc.get("books") or []:
        people, linked = book.get("people") or {}, book.get("linked") or {}
        for cid, (old, name, why, rows) in changes.get(book["source"], {}).items():
            if name != old:
                out.setdefault(book["source"], {})[cid] = name
            if cid not in people or cid not in linked:
                continue
            people[cid].update(name=name, evidence=rows, settled=why)
            people[cid].pop("recovered", None)
    for book in doc.get("books") or []:
        for cid, (_, name, _, _) in changes.get(book["source"], {}).items():
            person, linked = (book.get("people") or {}).get(cid), book.get("linked") or {}
            if not person or cid not in linked:
                continue
            groups, mine, key = _groups(doc), [(book, cid, person)], screenplay.name_key(name)
            others = [row for row in groups[linked[cid]] if row[0] is not book]
            near = [sid for sid, rows in groups.items() if key and sid not in linked.values() and key in _keys(rows)
                    and _authors(rows) & _authors(mine) and not _conflict(rows, mine)]
            if key and key in _keys(others):
                continue
            # Other chapters may have got the name just now too: they all go to the one who had it.
            had = [sid for sid in near if any(
                b["source"] not in changes or c not in changes[b["source"]] for b, c, _ in groups[sid])]
            near = had or near[:1]
            if len(near) == 1:
                linked[cid] = near[0]
            elif _keys(others):  # linked by a name that was not theirs
                sid = series_cast._next_sid(doc["characters"])
                doc["characters"].append({"id": sid, "name": None, "look": person.get("look") or "", "also_looks": [],
                                          "role": person.get("role") or "", "aliases": [], "seen_in": [], "lines": 0,
                                          "series": [book["series"]] if book.get("series") else []})
                linked[cid] = sid
    groups = _groups(doc)
    for person in doc.get("characters") or []:
        if person.get("aliases"):
            person["aliases"] = [n for n in person["aliases"] if screenplay.name_key(n) in _keys(groups.get(person["id"], []))]
    # A review of a name that is gone is settled.
    doc["conflicts"] = [c for c in doc.get("conflicts") or [] if c.get("chapter_id") not in out.get(c.get("source"), {})]
    return out


def _saved_names(chapters):
    """{source: {chapter ID: name}} of the people a summary would mention."""
    return {source: {cid: c.get("name") for cid, c in (s.get("cast") or {}).items() if isinstance(c, dict) and c.get("name")}
            for source, s in chapters.items()}


def _summary_is_old(folder, before):
    """Mark the chapters whose names changed: their story summary was written with the old ones.
    --refresh then writes it again, without reading a page. Returns how many."""
    n = 0
    for source, summary in load_chapters(folder).items():
        names = _saved_names({source: summary})[source]
        if names == before.get(source) or not (summary.get("made_with") or {}).get("summary"):
            continue
        del summary["made_with"]["summary"]
        path = os.path.join(folder, sidecar.SCREENPLAY_DIR, os.path.splitext(os.path.basename(source))[0] + ".json")
        sidecar.write(path, json.dumps(summary, indent=1, ensure_ascii=False))
        n += 1
    return n


def join_halves(doc, chapters):
    """Join two IDs of one chapter that are one person: one has the family name, the other the given
    name of the same person of this directory ("Yamada" and "Hana" of Yamada Hana). They must never
    share a panel, the pages must show the same sex, and their hair must not clash. Both get the whole name.
    Returns {source: {chapter ID: whole name}}."""
    groups = _groups(doc)
    whole = {}
    for sid, rows in groups.items():
        for key in _keys(rows):
            if len(key.split()) == 2:
                whole.setdefault(key, set()).add(sid)
    out = {}
    for book in doc.get("books") or []:
        summary, linked = chapters.get(book["source"]), book.get("linked") or {}
        if not summary:
            continue
        cast = summary.get("raw_cast") or summary.get("cast") or {}
        _, together = screenplay.id_stats([{"page": p.get("page"), "panels": [
            {"characters": pan.get("character_ids"), "dialogue": [{"speaker": d.get("speaker_id")} for d in pan.get("dialogue") or []]}
            for pan in p.get("panels") or []]} for p in summary.get("pages") or []])
        own = {}
        for cid, person in (book.get("people") or {}).items():
            if screenplay.name_key(person.get("name")):
                own.setdefault(screenplay.name_key(person["name"]), []).append(cid)
        for key, sids in whole.items():
            halves = [own.get(word) or [] for word in key.split()]
            if len(sids) != 1 or key in own or any(len(h) != 1 for h in halves):
                continue
            a, b = halves[0][0], halves[1][0]
            if ((min(a, b), max(a, b)) in together or not cast_partners.alike(cast.get(a) or {}, cast.get(b) or {})
                    or any(_conflict(groups[next(iter(sids))], [(book, c, book["people"][c])]) for c in (a, b))
                    or book.get("author") not in _authors(groups[next(iter(sids))])):
                continue
            for cid in (a, b):
                linked[cid] = next(iter(sids))
                book["people"][cid]["name"] = screenplay.reader_name(key)
                book["people"][cid].pop("recovered", None)
                out.setdefault(book["source"], {})[cid] = screenplay.reader_name(key)
    return out


def _names_by_person(doc):
    """Fill each series person's "called": [{name, kind, by: [series IDs], in: [sources]}]."""
    out = {}
    for book in doc.get("books") or []:
        linked = book.get("linked") or {}
        for r in book.get("called") or []:
            if linked.get(r["who"]):
                row = out.setdefault(linked[r["who"]], {}).setdefault(r["name"], {
                    "name": r["name"], "kind": r["kind"], "by": [], "in": []})
                row["by"] = list(dict.fromkeys(row["by"] + [linked[c] for c in r["by"] if linked.get(c)]))
                row["in"].append(book["source"])
    for person in doc.get("characters") or []:
        person["called"] = sorted(out.get(person["id"], {}).values(), key=lambda r: (KINDS.index(r["kind"]), r["name"]))


def second_pass(folder, doc, call, chat=None):
    """Go back over the chapters doc knows in folder. Changes doc and the chapters' files.
    Returns (people recovered, [(short, long)] joined, files changed, chapters not asked)."""
    chapters = load_chapters(folder)
    before = {b["source"]: dict(b.get("linked") or {}) for b in doc.get("books") or []}
    names_before = _saved_names(chapters)
    looked = look_at_pictures(folder, doc, chapters)
    if looked:
        print(f"second pass: looked at the hair in the pictures of {looked} chapter(s)", file=sys.stderr)
    renamed = settle_names(doc, chapters)
    known = {b["source"]: b.get("called") for b in doc.get("books") or []}
    failed = ask_names(doc, chapters, call)
    recovered = recover_names(doc, cast_volume.fitting(chapters))
    joined = join_short_names(doc, chapters)
    halves = join_halves(doc, chapters)
    if chat:
        series_cast._recompute_people(doc)
        # Those who are only ever unnamed here, once all names are in place.
        met = cast_partners.link(folder, doc, chapters, chat)
        if met:
            print(f"second pass: {len(met)} person(s) without a name linked to another chapter by partner and picture",
                  file=sys.stderr)
    for source, names in cast_partners.share_names(doc).items():
        halves.setdefault(source, {}).update(names)
    if joined:
        settled = {(b["source"], cid) for b in doc["books"] for cid, sid in b["linked"].items()
                   if before[b["source"]].get(cid) != sid or sid in {s for s, _, _ in joined}}
        doc["conflicts"] = [c for c in doc.get("conflicts") or [] if not (
            "longer name" in str(c.get("reason")) and (c.get("source"), c.get("chapter_id")) in settled)]
    series_cast._recompute_people(doc)
    _names_by_person(doc)
    changed = 0
    for book in doc.get("books") or []:
        whole = halves.get(book["source"], {})
        new = {cid: book["people"][cid] for source, cid in recovered if source == book["source"] and cid not in whole}
        if book["source"] in chapters and (
                new or whole or renamed.get(book["source"]) or book["linked"] != before[book["source"]] or book.get("called") != known[book["source"]]):
            series_cast.relink_saved(folder, book, {cid: p["name"] for cid, p in new.items()},
                                     renamed.get(book["source"]), whole)
            changed += 1
    changed += series_cast.backfill_saved(folder, doc)
    _summary_is_old(folder, names_before)
    return len(recovered) + sum(1 for rows in renamed.values() for name in rows.values() if name), [(short, full) for _, short, full in joined], changed, failed
