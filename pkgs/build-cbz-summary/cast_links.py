"""The second pass of --series-cast: once a directory is read, go back over its whole cast.

The first pass links a chapter to the earlier ones by name, so it cannot use a name that is
only printed later. This pass reads the saved screenplays (never a page). For each chapter it
asks the text model, twice, with the people listed both ways round, what each person is called:
real names, nicknames, pet names, titles and insults, and by whom. An answer counts only when
both agree on the person and a line of the chapter has the word. Then, in code,
  1. a person still without a name gets a real name or nickname found that way, if it does not
     belong to someone else there, and is linked to the person who has it in other chapters;
  2. a short name is joined to the one longer name it belongs to, when the chapters themselves
     call that person by both ("Hana" and "Yamada Hana").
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

import screenplay
import series_cast
import sidecar

MIN_LINES = 5
MAX_TEXT = 60000
REAL = ("full", "family", "given")
KINDS = (*REAL, "nickname", "pet", "title", "insult")
# Whatever the model calls these, they do not name anyone.
TITLES = {"SENSEI", "SENPAI", "SEMPAI", "KOHAI", "KOUHAI", "BOSS", "CHIEF", "MASTER", "MISTRESS", "EDITOR", "MANAGER",
          "DIRECTOR", "PRESIDENT", "TEACHER", "PROFESSOR", "DOCTOR", "CAPTAIN", "SIR", "MADAM", "MAAM", "MISS", "MISTER",
          "MR", "MRS", "MS", "SENIOR", "JUNIOR", "ROOKIE", "NEWBIE", "MOM", "MOTHER", "DAD", "FATHER", "BROTHER", "SISTER",
          "HUSBAND", "WIFE", "UNCLE", "AUNT", "AUNTIE"}
PETS = {"BABE", "BABY", "HONEY", "DARLING", "DEAR", "SWEETIE", "SWEETHEART", "LOVE", "CUTIE", "SUGAR", "BUDDY", "PAL"}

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
    return any(series_cast.clear_conflict(x.get("look"), y.get("look")) for _, _, x in a for _, _, y in b)


def join_short_names(doc, chapters):
    """Join a person known by one word to the only longer name with that word, when the short
    one's chapters print the rest of the name too, or the long one's use the short name and both
    looks share a fixed mark. Returns [(series ID kept, short name, long name)]."""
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
                    or (word in heard[longer[0]] and any(
                        series_cast.looks_agree(x.get("look"), y.get("look")) for _, _, x in a for _, _, y in b)))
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


def recover_names(doc):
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


def second_pass(folder, doc, call):
    """Go back over the chapters doc knows in folder. Changes doc and the chapters' files.
    Returns (people recovered, [(short, long)] joined, files changed, chapters not asked)."""
    chapters = load_chapters(folder)
    before = {b["source"]: dict(b.get("linked") or {}) for b in doc.get("books") or []}
    known = {b["source"]: b.get("called") for b in doc.get("books") or []}
    failed = ask_names(doc, chapters, call)
    recovered = recover_names(doc)
    joined = join_short_names(doc, chapters)
    if joined:
        settled = {(b["source"], cid) for b in doc["books"] for cid, sid in b["linked"].items()
                   if before[b["source"]].get(cid) != sid or sid in {s for s, _, _ in joined}}
        doc["conflicts"] = [c for c in doc.get("conflicts") or [] if not (
            "longer name" in str(c.get("reason")) and (c.get("source"), c.get("chapter_id")) in settled)]
    series_cast._recompute_people(doc)
    _names_by_person(doc)
    changed = 0
    for book in doc.get("books") or []:
        new = {cid: book["people"][cid] for source, cid in recovered if source == book["source"]}
        if book["source"] in chapters and (
                new or book["linked"] != before[book["source"]] or book.get("called") != known[book["source"]]):
            series_cast.relink_saved(folder, book, {cid: p["name"] for cid, p in new.items()})
            changed += 1
    changed += series_cast.backfill_saved(folder, doc)
    return len(recovered), [(short, full) for _, short, full in joined], changed, failed
