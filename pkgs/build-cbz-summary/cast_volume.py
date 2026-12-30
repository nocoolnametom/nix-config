"""Settle the names of a directory's people from the clues of all its chapters together.

A page reader often swaps who speaks and who is spoken to, or misreads a letter. One short
chapter cannot show that: its only line with a name gives the name to the wrong person. The
other chapters can. This module reads the saved screenplays (never a page, and no model) and
  1. learns for each name, from all chapters, the sex and the hair of the person who has it (the
     hair as described, and as the pictures show it: people.hair_tone);
  2. joins a one-letter misreading in one chapter to the name the other chapters have;
  3. votes again in each chapter: a line that gives a name to someone who cannot have it (the
     other sex, other hair) counts for the one who says it, if that person fits;
  4. gives a name that is printed in a chapter but reached nobody to the only unnamed person
     there who fits, when everyone else is ruled out.
A sex counts only when the pages showed it (people.py), so an older reading, which guessed it,
changes nothing here. The evidence in the sidecars stays as the reader wrote it, so the
same chapters always give the same names. Stories by different authors are kept apart.
"""
import re

import people
import screenplay
import series_cast

MIN_LINES = 5      # an unnamed person with fewer lines is not looked for
KNOWN = 4.0        # what a name needs in the other chapters before it is looked for in this one
ROUNDS = 4
STRONG = screenplay.STRONG_KINDS
_HONORIFIC = {"male": r"kun", "female": r"chan"}


def _hair(look):
    colors = series_cast._traits(look)[0]
    return "dark" if colors == {"dark"} else "fair" if colors == {"fair"} else None


class Chapter:
    def __init__(self, source, summary):
        self.source, self.author = source, summary.get("author") or ""
        self.pages = screenplay.infer_name_evidence(summary.get("pages") or [])
        self.cast = {cid: c for cid, c in (summary.get("raw_cast") or summary.get("cast") or {}).items()
                     if isinstance(c, dict)}
        self.lines = screenplay.line_counts(self.pages)
        self.rows, _ = screenplay.name_rows(self.pages)
        self.sex = {cid: c.get("sex") for cid, c in self.cast.items() if c.get("sex_shown_by") and c.get("sex")}
        tone = {cid: people.hair_tone(c) for cid, c in self.cast.items()}
        self.ink = {cid: t for cid, t in tone.items() if t in ("dark", "light")}
        self.hair = {cid: _hair(people.look_to_compare(c)) for cid, c in self.cast.items()}
        self.words = {w for p in self.pages for pan in p.get("panels") or [] for d in pan.get("dialogue") or []
                      for w in re.findall(r"[A-Z]+", str(d.get("text") or "").upper())}
        self.names, self.report = {}, {}

    def vote(self, spell=None, fits=None):
        self.names, self.report = screenplay.resolve_names(self.pages, spell, fits)


def misreadings(chapters):
    """{misread name: right name}. The misread one is in one chapter only, in a few lines and never on
    a card or in an introduction; the right one is one letter off, in two or more chapters. A
    heading with a name in it ("Tea Time With Mori"), used once, is that name too."""
    where, count, strong = {}, {}, set()
    for ch in chapters:
        for r in ch.rows:
            where.setdefault(r["name"], set()).add(ch.source)
            count[r["name"]] = count.get(r["name"], 0) + 1
            if r["kind"] in STRONG:
                strong.add(r["name"])
    out = {}
    for name in where:
        words = name.split()
        if len(words) > 2 and count[name] == 1:
            part = [n for n in where if len(n.split()) < len(words) and len(where[n]) > 1 and set(n.split()) <= set(words)]
            if len(part) == 1:
                out[name] = part[0]
                continue
        if len(where[name]) > 1 or count[name] > 3 or name in strong:
            continue
        near = [n for n in where if n != name and len(where[n]) > 1 and count[n] >= 3 * count[name]
                and len(n.split()) == len(name.split()) and screenplay._close_spelling(name, n)]
        if len(near) == 1:
            out[name] = near[0]
    return out


class Names:
    """What the chapters show about the owner of each name."""

    def __init__(self, chapters, spell):
        keys = {spell.get(r["name"], r["name"]) for ch in chapters for r in ch.rows}
        self.whole = screenplay.cluster_names(keys)
        self.facts = {}
        for ch in chapters:
            for cid, name in ch.names.items():
                score = min(6.0, ch.report["scores"].get(f"{cid} = {name}", 0))
                for what, value in (("sex", ch.sex.get(cid)), ("hair", ch.hair.get(cid)), ("ink", ch.ink.get(cid))):
                    if value and score > 0:
                        self._add(name, ch.source, what, value, score)
                if score > 0:
                    self._add(name, ch.source, "named", "yes", score)
            for r in ch.rows:
                name = spell.get(r["name"], r["name"])
                for sex, ending in _HONORIFIC.items():
                    if re.search(screenplay._said_name(r["name"]) + r"\W*" + ending + r"\b", r["quote"] or "", re.I):
                        self._add(name, ch.source, "sex", sex, 0.5)

    def _add(self, name, source, what, value, score):
        name = self.whole.get(name, name)
        if name:
            row = self.facts.setdefault(name, {}).setdefault(what, {})
            row.setdefault(value, {})
            row[value][source] = row[value].get(source, 0) + score

    def total(self, name, what, value, without=None):
        rows = self.facts.get(self.whole.get(name, name), {}).get(what, {}).get(value, {})
        return sum(n for source, n in rows.items() if source != without)

    def known(self, name, what, without=None):
        """The sex or hair of this name's owner, when the chapters agree by two to one."""
        values = {v: self.total(name, what, v, without) for v in self.facts.get(self.whole.get(name, name), {}).get(what, {})}
        if not values:
            return None
        best = max(values, key=values.get)
        rest = max((n for v, n in values.items() if v != best), default=0)
        # Hair needs more than one chapter: a black and white page shows it badly.
        chapters = len(set(self.facts[self.whole.get(name, name)][what][best]) - {without})
        enough = values[best] >= 2 and (what == "sex" or chapters > 1)
        return best if enough and values[best] >= 2 * rest else None


def _fits(ch, names):
    def fits(cid, name):
        if ch.sex.get(cid) == "male" and people.name_is_hers(name) \
                and names.known(name, "sex", without=ch.source) != "male":
            return None  # but whose name it is is not known
        for what, mine in (("sex", ch.sex.get(cid)), ("hair", ch.hair.get(cid)), ("ink", ch.ink.get(cid))):
            # The other chapters must say so, and still do with this one counted: of two chapters
            # that contradict each other, neither corrects the other.
            known = names.known(name, what)
            if known and mine and known != mine and known == names.known(name, what, without=ch.source):
                return False
        return True
    return fits


def _by_elimination(ch, names, spell, fits):
    """{ID: name} for a name printed here that belongs to nobody yet, and the only one it can be."""
    taken = set(ch.names.values())
    said = {spell.get(r["name"], r["name"]) for r in ch.rows}
    said |= {n for n in names.facts if len(n) >= 4 and set(n.split()) & {w for w in ch.words if len(w) >= 4}}
    loose = set()
    for name in said:
        whole = names.whole.get(name, name)
        if whole and names.known(whole, "sex") and names.total(whole, "named", "yes", without=ch.source) >= KNOWN \
                and not any(names.whole.get(t, t) == whole for t in taken):
            loose.add(whole)
    # Only people who are really in the chapter; one whose sex was not shown could be anyone.
    # Nor one who is spoken to by a name that cannot be theirs: several people may share that ID.
    muddled = {r["not_theirs"] for r in ch.report["evidence"] if r.get("not_theirs") and r["kind"] == "addressed"}
    unnamed = [cid for cid, n in ch.lines.items() if cid in ch.cast and n >= MIN_LINES and cid not in ch.names
               and cid not in muddled]
    could = {name: [cid for cid in unnamed if fits(cid, name)] for name in loose}
    out = {}
    for name, ids in could.items():
        if len(ids) > 1:
            # Some lines may say which of them, too few or too weak to name anyone by themselves.
            meant = {r["who"] for r in ch.report["evidence"] if r.get("who") in ids
                     and names.whole.get(r["name"], r["name"]) == name}
            ids = list(meant) if len(meant) == 1 else ids
        if len(ids) != 1 or ch.sex.get(ids[0]) != names.known(name, "sex"):
            continue
        cid = ids[0]
        says = sum(1 for r in ch.report["evidence"] if r.get("speaker") == cid and r["kind"] == "addressed"
                   and names.whole.get(r["name"], r["name"]) == name)
        if says < 2 and not any(cid in other for n, other in could.items() if n != name):
            out[cid] = name
    return out


def assemble(chapters):
    """{source: (names {ID: name key}, how {ID: "vote" or "only one it can be"}, fits)} for one
    author's chapters: {source: saved screenplay}."""
    chs = [Chapter(source, summary) for source, summary in chapters.items()]
    spell = misreadings(chs)
    for ch in chs:
        ch.vote(spell)
    names = Names(chs, spell)
    for _ in range(ROUNDS):
        before = [dict(ch.names) for ch in chs]
        for ch in chs:
            ch.vote(spell, _fits(ch, names))
        names = Names(chs, spell)
        if before == [ch.names for ch in chs]:
            break
    out = {}
    for ch in chs:
        fits = _fits(ch, names)
        blocked = screenplay.review_ids(ch.pages, ch.names)
        found = {cid: n for cid, n in ch.names.items() if cid not in blocked}
        how = dict.fromkeys(found, "vote")
        for cid, name in _by_elimination(ch, names, spell, fits).items():
            if cid not in blocked:
                found[cid], how[cid] = name, "only one it can be"
        out[ch.source] = (found, how, fits, ch)
    return out


def fitting(chapters):
    """{source: fits(ID, name)}: False for a person who cannot have that name, by all chapters."""
    by_author = {}
    for source, summary in chapters.items():
        by_author.setdefault(summary.get("author") or "", {})[source] = summary
    return {source: rows[2] for group in by_author.values() for source, rows in assemble(group).items()}


def changes(chapters):
    """{source: {ID: (old name, new name or None, why, evidence)}} where the chapters together show
    something else than the saved name, and where that was found before (old and new are the same)."""
    by_author = {}
    for source, summary in chapters.items():
        by_author.setdefault(summary.get("author") or "", {})[source] = summary
    out = {}
    for group in by_author.values():
        for source, (found, how, fits, ch) in assemble(group).items():
            whole = screenplay.cluster_names({r["name"] for r in ch.report["evidence"]} | set(found.values()))

            def names_of(key):
                return whole.get(key) or key
            saved = {cid: screenplay.name_key(p.get("name")) for cid, p in ch.cast.items()}
            rows = ch.report["evidence"]
            misread = {r["read_as"] for r in rows if r.get("read_as")}
            right = {r["name"] for r in rows}
            unclean = {r["raw"] for r in rows if r["raw"] != r["name"]} - right
            # What an older version named someone by, and no longer counts: a title, a card that was
            # only spoken, one line among mixed-up ones.
            gone = {(r["not_card_of"], names_of(r["name"])) for r in rows if r.get("not_card_of")}
            gone |= {tuple(row.split(" = ", 1)) for row in ch.report["held"]}
            gone = {(cid, key) for cid, key in gone if names_of(found.get(cid)) != key}
            # Otherwise a new vote on the same lines is no reason to give up a name: only what the other
            # chapters show, or a spelling that is known to be wrong.
            stays = {cid for cid, key in saved.items() if key and fits(cid, key) and key not in misread | unclean
                     and not screenplay.is_title(key) and (cid, names_of(key)) not in gone}
            held = {names_of(key) for cid, key in saved.items() if cid in stays}
            for cid, person in ch.cast.items():
                old, new = person.get("name"), found.get(cid)
                settled = person.get("name_from") == "volume"
                if person.get("name_from") in ("second pass", "whole name") or cid in stays and not settled:
                    continue  # those have their own checks (cast_links.py)
                if new and names_of(new) in held and not settled:
                    new = None
                if not new and not saved[cid]:
                    continue
                why = how[cid] if new else (
                    "does not fit the other chapters" if not fits(cid, saved[cid]) else "not enough shows that name")
                evidence = [{k: r.get(k) for k in ("kind", "name", "quote")} for r in rows
                            if r.get("who") == cid and new and series_cast._names_compatible(r["name"], new)]
                out.setdefault(source, {})[cid] = (old, screenplay.reader_name(new) if new else None, why, evidence)
    return out
