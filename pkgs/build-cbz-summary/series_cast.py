"""Series-level cast and plot continuity across separate chapter CBZs.

Each CBZ is still read on its own (appearance IDs C1, C2... restart per book).
This module keeps a registry beside a series so later chapters can:

  * match a chapter's people by name to those of earlier chapters, once it has been read
    (doubtful matches are listed as conflicts, not linked)
  * give this chapter's cast stable series IDs (S1, S2...)
  * keep plot threads (who, which chapters, the latest synopsis), not one chopped blob

File format (JSON), kept next to the library like the other sidecars:

  <folder>/.series-cast/<series-key>.json
  <folder>/.series-cast/crops/<series-key>/S1-1.jpg

  {
    "format": "build-cbz-summary/series-cast 2",
    "series": "<display name>",
    "key": "<filesystem-safe key>",
    "characters": [
      {"id": "S1", "name": "Hanako", "look": "...", "also_looks": ["..."],
       "role": "...", "aliases": ["HANAKO"], "seen_in": ["ch01.cbz"], "lines": 12,
       "crops": ["crops/<key>/S1-1.jpg"], "sigs": [{"hair": [...], "grid": [...], "dhash": [...]}]}
    ],
    "threads": [
      {"id": "P1", "status": "open", "characters": ["S1"], "chapters": ["ch01.cbz"],
       "summaries": {"ch01.cbz": "..."}, "chapter_cast": {"ch01.cbz": ["S1"]}}
    ],
    "plot_so_far": "<derived from open threads, for older readers>",
    "books": [{"source": "ch01.cbz", "date": "2026-01-01", "linked": {"C1": "S1"},
               "line_counts": {"C1": 12}}],
    "tool": "build-cbz-summary ...",
    "date": "..."
  }

A name conflict never merges two people. Crops come from Magiv3 person boxes on pages
where the screenplay's letter map says who that box is. Rebuild a registry from
already-written .screenplay sidecars with rebuild_from_screenplays().
"""
from __future__ import annotations

import base64
import datetime
import io
import json
import os
import re

from PIL import Image

import screenplay
import sidecar

FORMAT = "build-cbz-summary/series-cast 2"
FORMATS = {FORMAT, "build-cbz-summary/series-cast 1"}
SERIES_DIR = ".series-cast"
# Cosine on the hair grid, plus a hairstyle hash. Tuned on synthetic head crops in
# series_cast.test.py: same person with a small shift stays above, a different hair color
# or hairstyle stays below. A second candidate within CROP_MARGIN blocks the link.
MIN_CROP = 0.86
CROP_MARGIN = 0.04
# A name match whose crops score below this is a different person. Above MIN_CROP the
# face agrees; between the two we keep the name link, because a bad angle is not a conflict.
CROP_CONFLICT = 0.70
GRID_W, GRID_H = 6, 8

def write_bytes(path, data):
    """Write bytes atomically, group-writable like sidecar.write."""
    folder = os.path.dirname(path)
    if not os.path.isdir(folder):
        os.makedirs(folder, exist_ok=True)
        try:
            os.chmod(folder, os.stat(os.path.dirname(folder)).st_mode & 0o7777)
        except OSError:
            pass
    umask = os.umask(0)
    os.umask(umask)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.chmod(tmp, (0o666 & ~umask) | 0o060)
    os.replace(tmp, path)


def _box(b):
    return screenplay._box(b)


def head_image(im, box):
    """Hair-and-face crop from a person box. None if the box is too small to recognize.

    A tall box is a body: keep the upper portion (hair and face), not the clothes.
    A squat box is already a head or bust: keep all of it."""
    x1, y1, x2, y2 = _box(box)
    w, h = x2 - x1, y2 - y1
    if w < 12 or h < 12:
        return None
    if h / max(w, 1) >= 1.4:
        y2 = y1 + h * 0.58
    pad_x, pad_y = w * 0.04, (y2 - y1) * 0.04
    x1 = max(0, x1 - pad_x)
    y1 = max(0, y1 - pad_y)
    x2 = min(im.width, x2 + pad_x)
    y2 = min(im.height, y2 + pad_y)
    if x2 - x1 < 12 or y2 - y1 < 12:
        return None
    return im.crop((int(x1), int(y1), int(x2), int(y2))).convert("RGB")


def _norm(vec):
    n = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / n for v in vec]


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def dhash(im, size=8):
    """Difference hash: 1 where a pixel is brighter than the one on its right."""
    g = im.convert("L").resize((size + 1, size), Image.Resampling.BOX)
    pix = list(g.getdata())
    w = size + 1
    bits = []
    for y in range(size):
        row = y * w
        for x in range(size):
            bits.append(1 if pix[row + x] > pix[row + x + 1] else 0)
    return bits


def signature(crop):
    """Appearance signature of a head crop: hair color, face/hair layout, hairstyle hash.

    Clothes are already outside the crop. The hash is what separates two people who
    share a hair color but not a hairstyle; color alone cannot."""
    small = crop.resize((GRID_W, GRID_H), Image.Resampling.BOX)
    pix = list(small.getdata())
    hair_rows = max(1, int(GRID_H * 0.4))
    hair, grid = [], []
    for i, (r, g, b) in enumerate(pix):
        rgb = (r / 255.0, g / 255.0, b / 255.0)
        grid.extend(rgb)
        if i < hair_rows * GRID_W:
            hair.extend(rgb)
    return {"hair": _norm(hair), "grid": _norm(grid), "dhash": dhash(crop)}


def crop_score(a, b):
    """0..1 similarity of two signatures. Hair color gates the score; the hash breaks ties."""
    if not a or not b:
        return 0.0
    hair = _dot(a["hair"], b["hair"])
    grid = _dot(a["grid"], b["grid"])
    bits = a.get("dhash") or []
    other = b.get("dhash") or []
    if bits and other and len(bits) == len(other):
        ham = sum(x != y for x, y in zip(bits, other)) / len(bits)
    else:
        ham = 0.5
    # Different hair color cannot be the same person, however the layout lines up.
    if hair < 0.9:
        return hair * 0.5
    return 0.45 * hair + 0.2 * grid + 0.35 * (1.0 - ham)


def jpeg_bytes(im, edge=160, quality=75):
    out = im.convert("RGB")
    out.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def _median_score(chapter_sigs, series_sigs):
    """Median of each chapter crop's best match against the series person's crops."""
    if not chapter_sigs or not series_sigs:
        return 0.0
    scores = [max(crop_score(cs, ss) for ss in series_sigs) for cs in chapter_sigs]
    scores.sort()
    return scores[len(scores) // 2]


def empty(series="", key=""):
    return {
        "format": FORMAT,
        "series": series or "",
        "key": key or sanitize_key(series or "unknown"),
        "characters": [],
        "plot_so_far": "",
        "books": [],
        "tool": "",
        "date": "",
    }


def sanitize_key(name):
    """Filesystem-safe series key: letters, digits, dots, dashes and underscores."""
    s = re.sub(r"[^\w.\-]+", "_", (name or "unknown").strip(), flags=re.UNICODE)
    s = re.sub(r"_+", "_", s).strip("._-") or "unknown"
    return s[:120]


def author_key(fields):
    """Order-independent author key. 'Example Author' and 'Author, Example' match.

    Word order and 'and' / '&' are ignored so co-author order does not split a volume.
    Empty when ComicInfo has no Writer or Penciller."""
    raw = " ".join((fields or {}).get(k) or "" for k in ("Writer", "Penciller"))
    words = sorted({w.casefold() for w in re.findall(r"[A-Za-z0-9]+", raw)
                    if w.casefold() not in {"and", "with"}})
    return sanitize_key("_".join(words)) if words else ""


def series_key_from_fields(fields, path=""):
    """Grouping key and display name from ComicInfo fields and/or the book path.

    Prefers the author set (so a sequel filed under another series title still meets
    its cast), then ComicInfo Series, then the parent folder, then the file stem with a
    trailing chapter number stripped. A multi-author volume keys on the whole set, so
    its chapters share a registry even when a solo work by one of them uses another."""
    fields = fields or {}
    series = (fields.get("Series") or "").strip()
    authors = author_key(fields)
    if authors:
        return authors, series or authors
    if series:
        return sanitize_key(series), series
    folder = os.path.basename(os.path.dirname(os.path.abspath(path))) if path else ""
    if folder and folder not in (".", "", "/"):
        return sanitize_key(folder), folder
    stem = os.path.splitext(os.path.basename(path or "unknown"))[0]
    stem = re.sub(
        r"[\s._-]*(?:ch(?:apter)?|vol(?:ume)?|v|c|#)?\s*\d+(?:\.\d+)?\s*$",
        "",
        stem,
        flags=re.I,
    ).strip(" ._-\t") or stem
    return sanitize_key(stem), stem


def folder_key(cbz):
    """(key, display name) of the registry for this book: its directory.

    One directory is one volume or series, so its chapters share a cast. ComicInfo's Series
    is not used: it can be missing or differ between chapters of one directory. The same
    author's other directories keep their own registry."""
    folder = os.path.basename(os.path.dirname(os.path.abspath(cbz))) or "unknown"
    return sanitize_key(folder), folder


def paths(cbz, key):
    """Path of the series-cast file for this book and key (beside the book's folder)."""
    folder = os.path.dirname(os.path.abspath(cbz))
    return os.path.join(folder, SERIES_DIR, f"{key}.json")


def load(path):
    """The registry at path if it is in this format; else None."""
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("format") not in FORMATS:
        return None
    doc.setdefault("characters", [])
    doc.setdefault("books", [])
    doc.setdefault("threads", [])
    doc.setdefault("plot_so_far", "")
    doc["format"] = FORMAT
    return doc


def save(path, doc):
    """Write the registry atomically (same group-mode rules as sidecar.write)."""
    sidecar.write(path, json.dumps(doc, indent=2, ensure_ascii=False) + "\n")


def _name_forms(person):
    """All name_key forms this series person is known by."""
    names = []
    if person.get("name"):
        names.append(person["name"])
    for a in person.get("aliases") or []:
        names.append(a)
    return {screenplay.name_key(n) for n in names if screenplay.name_key(n)}


def _all_looks(person):
    looks = []
    if person.get("look"):
        looks.append(person["look"])
    for extra in person.get("also_looks") or []:
        if extra and extra not in looks:
            looks.append(extra)
    return looks


def person_sigs(person):
    """Stored signatures for a series person (already computed when the crop was saved)."""
    return [s for s in (person.get("sigs") or []) if isinstance(s, dict) and s.get("hair")]


_COLOR = {
    "black": "dark", "dark": "dark", "brown": "brown", "brunette": "brown",
    "blonde": "fair", "blond": "fair", "light": "fair", "white": "fair", "silver": "fair",
    "pink": "pink", "red": "red", "orange": "red", "blue": "blue", "green": "green", "purple": "purple",
}
_STYLE = {
    "bob": "bob", "ponytail": "ponytail", "twintails": "twintails", "twintail": "twintails",
    "pigtails": "twintails", "pigtail": "twintails", "braid": "braid", "braids": "braid",
    "bun": "bun", "mohawk": "mohawk", "afro": "afro",
}


def _traits(look):
    words = set(re.findall(r"[a-z]+", (look or "").casefold()))
    return ({_COLOR[w] for w in words if w in _COLOR}, {_STYLE[w] for w in words if w in _STYLE})


def looks_conflict(a, b):
    """True when both looks state a hair color or a hairstyle and they disagree.

    Silence is not a contradiction: 'short dark hair' does not deny glasses that the
    other description mentions."""
    ca, sa = _traits(a)
    cb, sb = _traits(b)
    if ca and cb and not (ca & cb):
        return True
    if sa and sb and not (sa & sb):
        return True
    return False


_FEMALE = {"woman", "female", "girl", "lady", "breasts", "bust", "busty"}
_MALE = {"man", "male", "boy", "guy", "beard"}


def _gender(look):
    """"f" or "m" when the look states only one of them, else None."""
    words = set(re.findall(r"[a-z]+", (look or "").casefold()))
    f, m = bool(words & _FEMALE), bool(words & _MALE)
    return None if f == m else ("f" if f else "m")


def clear_conflict(a, b):
    """True when two looks cannot be one person even after a new hairstyle: a man and a
    woman, or two different hair colors."""
    ga, gb = _gender(a), _gender(b)
    ca, cb = _traits(a)[0], _traits(b)[0]
    return bool((ga and gb and ga != gb) or (ca and cb and not (ca & cb)))


_MARKS = {"glasses", "bob", "ponytail", "braid", "braids", "bun", "fangs", "beard", "scar", "mole", "freckles"}


def look_marks(text):
    return set(re.findall(r"[a-z]+", (text or "").casefold())) & _MARKS


def looks_agree(a, b):
    """True when both looks state a fixed mark (glasses, a hairstyle) and share one."""
    ma, mb = look_marks(a), look_marks(b)
    return bool(ma and mb and ma & mb)


def evidence_weight(rows):
    """Strongest name evidence on file. A card or introduction outranks being addressed."""
    return max((screenplay.WEIGHTS.get(r.get("kind"), 0) for r in rows or [] if isinstance(r, dict)), default=0)


def _names_compatible(a, b):
    ak, bk = screenplay.name_key(a), screenplay.name_key(b)
    if not ak or not bk:
        return True
    pair = screenplay.cluster_names([ak, bk])
    return bool(pair.get(ak) and pair.get(ak) == pair.get(bk))


def _identity_fragment(a, b):
    """True when one name is the other plus an identity word, not only a job word."""
    aw, bw = (a or "").split(), (b or "").split()
    if not aw or not bw or len(aw) == len(bw):
        return False
    short, long_ = (aw, bw) if len(aw) < len(bw) else (bw, aw)
    if not all(word in long_ for word in short):
        return False
    return any(word not in short and word not in screenplay._JOB_WORDS for word in long_)


def names_confirmed(chapter_name, series_name, title="", same_series=False):
    """A name link needs more than a shared token.

    A full name of two or more words can link on its own. A single name (Yuki) or a
    fragment (Mori against Mori Emi) does not: an anthology in one folder would merge
    strangers. A chapter title that contains the missing words is the second signal.
    """
    a, b = screenplay.name_key(chapter_name), screenplay.name_key(series_name)
    if not a or not b or not _names_compatible(a, b):
        return False
    # An exact name links. A one-word exact name only links inside the same series:
    # two stories by one author can each have a Yuki.
    if a == b and (len(a.split()) >= 2 or same_series):
        return True
    # "Ultimate Editor Nao" and "Nao" are the same person. "Ms Mori" and "Captain Mori" are not.
    def identity(key):
        return " ".join(w for w in key.split() if w not in screenplay._JOB_WORDS)
    # Only when a job word was actually removed. A bare "Yuki" is not confirmed by this.
    if identity(a) and identity(a) == identity(b) and (identity(a) != a or identity(b) != b):
        return True
    longer = a if len(a.split()) >= len(b.split()) else b
    shorter = b if longer == a else a
    missing = [t for t in longer.split() if t not in shorter.split()]
    title_tokens = set()
    for word in re.findall(r"[A-Za-z]+", re.sub(r"[-']", " ", title or "")):
        title_tokens.update((screenplay.name_key(word) or "").split())
    return bool(missing) and all(t in title_tokens for t in missing)


def match_chapter(doc, chapter_cast, lines=None, crop_sigs=None, min_crop=MIN_CROP, conflicts=None,
                  hints=None, title="", series_name="", author=""):
    """Map this chapter's appearance IDs to series IDs.

    Returns {chapter_id: series_id}. Name matches need names_confirmed(). A stated
    hair-color or hairstyle clash blocks the link even then. hints are the vision
    model's =SERIES lines ({chapter_id: series_id}); they are recorded for review and
    never link anyone. Crop scores are not
    used: on real black-and-white pages they do not separate people.

    author is this chapter's author_key. An anthology directory holds unrelated stories, so
    a one-word name does not reach a person known only from another author's
    chapters; that is recorded for review. A full name can.
    """
    lines = lines or {}
    people = list(doc.get("characters") or [])
    wrote = {}
    for book in doc.get("books") or []:
        for linked_id in (book.get("linked") or {}).values():
            wrote.setdefault(linked_id, set()).add(book.get("author") or "")

    def same_author(sid):
        return sid not in wrote or author in wrote[sid]

    def reachable(nk, sid):
        return len(nk.split()) >= 2 or same_author(sid)

    by_name = {}
    for p in people:
        for nk in _name_forms(p):
            if not reachable(nk, p["id"]):
                continue
            # Ambiguous shared tokens (a surname used by two people) map to None.
            # A word of a longer name is not indexed: "Nao" must not be captured by "Emi Nao".
            by_name[nk] = None if nk in by_name and by_name[nk] != p["id"] else p["id"]
    # A one-word name is not stored on the person when the only evidence is being
    # addressed. The chapter record still has it, and an exact match may use it
    # inside the same series.
    for book in doc.get("books") or []:
        if series_name and book.get("series") != series_name:
            continue
        for chapter_id, linked_id in (book.get("linked") or {}).items():
            nk = screenplay.name_key(((book.get("people") or {}).get(chapter_id) or {}).get("name"))
            if nk and reachable(nk, linked_id):
                by_name[nk] = None if nk in by_name and by_name[nk] != linked_id else linked_id

    # Cluster chapter names the same way resolve_names does, so "EMI" matches "MORI EMI".
    chapter_names = {}
    for cid, c in (chapter_cast or {}).items():
        nk = screenplay.name_key(c.get("name"))
        if nk:
            chapter_names[cid] = nk
    clustered = screenplay.cluster_names(chapter_names.values()) if chapter_names else {}

    linked, used = {}, set()
    # 1) Name matches, strongest first (more dialogue first).
    order = sorted(chapter_cast or {}, key=lambda c: -lines.get(c, 0))
    for cid in order:
        nk = chapter_names.get(cid)
        if not nk:
            continue
        canon = clustered.get(nk, nk)
        if canon is None:
            continue
        # Direct key, or any series form that clusters with this name.
        candidates = []
        for snk, sid in by_name.items():
            if sid is None or sid in used:
                continue
            if snk == canon or snk == nk:
                candidates.append(sid)
            else:
                # Nickname / full-name: reuse cluster_names over the pair.
                # A short name is not a match for a longer name that adds another
                # identity word ("Nao" against "Emi Nao"). Job words do not count.
                pair = screenplay.cluster_names([canon, snk])
                if pair.get(canon) and pair.get(canon) == pair.get(snk) and not _identity_fragment(canon, snk):
                    candidates.append(sid)
        # Unique candidate only.
        candidates = list(dict.fromkeys(candidates))
        if not candidates:
            # A word shared with a longer name is ambiguous. An exact full-name match is not.
            fragments = list(dict.fromkeys(
                sid for snk, sid in by_name.items() if sid and _identity_fragment(nk, snk)))
            if len(fragments) == 1 and conflicts is not None:
                conflicts.append({"chapter_id": cid, "series_id": fragments[0],
                                  "name": (chapter_cast.get(cid) or {}).get("name"),
                                  "reason": "name is only part of a longer name"})
            exact_ids = [p["id"] for p in people if screenplay.name_key(p.get("name")) == nk]
            for book in doc.get("books") or []:
                if series_name and book.get("series") != series_name:
                    continue
                for chapter_id, linked_id in (book.get("linked") or {}).items():
                    if screenplay.name_key(((book.get("people") or {}).get(chapter_id) or {}).get("name")) == nk:
                        exact_ids.append(linked_id)
            exact_ids = list(dict.fromkeys(exact_ids))
            strangers = [sid for sid in exact_ids if not reachable(nk, sid)]
            exact_ids = [sid for sid in exact_ids if sid not in strangers and sid not in used]
            if strangers and not exact_ids and conflicts is not None:
                conflicts.append({"chapter_id": cid, "series_id": strangers[0],
                                  "name": (chapter_cast.get(cid) or {}).get("name"),
                                  "reason": "same name in another author's story"})
            if len(exact_ids) == 1:
                candidates = exact_ids
        if len(candidates) == 1:
            sid = candidates[0]
            person = next(p for p in people if p["id"] == sid)
            chapter_name = (chapter_cast.get(cid) or {}).get("name")
            same_series = bool(series_name) and series_name in (person.get("series") or [])
            known = [person.get("name")] if person.get("name") else []
            for book in doc.get("books") or []:
                if series_name and book.get("series") != series_name:
                    continue
                for chapter_id, linked_id in (book.get("linked") or {}).items():
                    if linked_id != person["id"]:
                        continue
                    known.append(((book.get("people") or {}).get(chapter_id) or {}).get("name"))
            known = [n for n in known if n]
            # "Nao" is part of "Emi Nao" as well as a name of its own. Do not pick one;
            # leave that link for review. An exact "Nao" still matches another "Nao".
            longer = [n for n in known
                      if screenplay.name_key(chapter_name) in screenplay.name_key(n).split()
                      and any(w not in screenplay._JOB_WORDS and w not in screenplay.name_key(chapter_name).split()
                              for w in screenplay.name_key(n).split())]
            if not any(names_confirmed(chapter_name, n, title=title, same_series=same_series) for n in known) and not longer:
                continue
            if longer:
                if conflicts is not None:
                    conflicts.append({"chapter_id": cid, "series_id": sid, "name": chapter_name,
                                      "reason": "name is only part of a longer name"})
                continue
            def jobless(text):
                return " ".join(w for w in screenplay.name_key(text).split() if w not in screenplay._JOB_WORDS)
            exact = any(screenplay.name_key(chapter_name) == screenplay.name_key(n)
                        or (jobless(chapter_name) and jobless(chapter_name) == jobless(n)) for n in known)
            chapter_look = (chapter_cast.get(cid) or {}).get("look") or ""
            stored_look = person.get("look") or ""
            partial = not exact
            marks = look_marks(chapter_look)
            reason = None
            style = marks & {"ponytail", "bob", "braid", "braids", "bun", "twintails"}
            if clear_conflict(chapter_look, stored_look):
                reason = "look"
            elif exact and same_series:
                pass  # a new hairstyle does not make an exact name in one directory someone else
            elif looks_conflict(chapter_look, stored_look) or (style and not (style & look_marks(stored_look))):
                reason = "look"
            elif partial and not looks_agree(chapter_look, stored_look):
                # "Hanako" plus a title that contains "Yamada" is not enough when the
                # face description does not share a fixed mark. That is how a swapped
                # earlier chapter captures the real person.
                reason = "partial name without a shared look"
            if reason:
                if conflicts is not None:
                    conflicts.append({"chapter_id": cid, "series_id": sid, "name": chapter_name,
                                      "reason": reason})
                continue
            linked[cid] = sid
            used.add(sid)

    # 2) The vision model's own match is only a suggestion. In a test it linked two strangers
    # with the same kind of hair and glasses, so a link needs a name.
    for cid, sid in (hints or {}).items():
        if cid not in linked and sid not in used and any(p["id"] == sid for p in people) and conflicts is not None:
            conflicts.append({"chapter_id": cid, "series_id": sid,
                              "name": (chapter_cast.get(cid) or {}).get("name"),
                              "reason": "suggested by the model, without a name"})
    return linked


def _next_sid(people):
    n = 0
    for p in people:
        m = re.match(r"S(\d+)$", str(p.get("id") or ""), re.I)
        if m:
            n = max(n, int(m.group(1)))
    return f"S{n + 1}"


def _undo_book(doc, people, source):
    """Drop an earlier merge of this same file so a rerun does not double-count lines."""
    if not source:
        return
    kept = []
    for book in doc.get("books") or []:
        if book.get("source") != source:
            kept.append(book)
            continue
        counts = book.get("line_counts") or {}
        for cid, sid in (book.get("linked") or {}).items():
            person = people.get(sid)
            if not person:
                continue
            person["lines"] = max(0, int(person.get("lines") or 0) - int(counts.get(cid, 0)))
    doc["books"] = kept
    still = {}
    for book in doc["books"]:
        for sid in (book.get("linked") or {}).values():
            still.setdefault(sid, set()).add(book.get("source"))
    for person in people.values():
        person["seen_in"] = [s for s in (person.get("seen_in") or []) if s in still.get(person["id"], ())]


def _attach_crops(person, sigs, files, crop_dir, key):
    """Keep a few non-duplicate head crops and their signatures on this series person."""
    person.setdefault("sigs", [])
    person.setdefault("crops", [])
    added = 0
    for sig in sigs or []:
        if not isinstance(sig, dict) or not sig.get("hair"):
            continue
        if any(crop_score(sig, old) >= 0.97 for old in person["sigs"]):
            continue
        stored = {"hair": [round(v, 4) for v in sig["hair"]], "grid": [round(v, 4) for v in sig["grid"]],
                  "dhash": list(sig.get("dhash") or [])}
        person["sigs"].append(stored)
        added += 1
    person["sigs"] = person["sigs"][-6:]
    if not added:
        return
    for src in files or []:
        if len(person["crops"]) >= 4 or not src or not os.path.isfile(src):
            continue
        rel = os.path.join("crops", key or "unknown", f"{person['id']}-{len(person['crops']) + 1}.jpg")
        write_bytes(os.path.join(crop_dir, rel), open(src, "rb").read())
        if rel not in person["crops"]:
            person["crops"].append(rel)
    person["crops"] = person["crops"][-4:]


def _next_pid(threads):
    n = 0
    for t in threads:
        m = re.match(r"P(\d+)$", str(t.get("id") or ""), re.I)
        if m:
            n = max(n, int(m.group(1)))
    return f"P{n + 1}"


def is_manga(fields):
    """ComicInfo Manga=Yes... is a manga. A western comic leaves this empty or No.

    Language and the order of the author's name are not the signal: a translated
    manga is LanguageISO=en, and 'Author Example' is the same person as 'Example Author'.
    """
    return str((fields or {}).get("Manga") or "").casefold().startswith("yes")


def update_threads(doc, source, sids, synopsis, series_name="", carry_plot=True):
    """Fold this chapter into a plot thread of the same ComicInfo series.

    A western book (carry_plot false) keeps no cross-book plot: a parody that reuses
    familiar faces is not a sequel. A manga thread never absorbs a different series
    by the same author. Each thread keeps every chapter synopsis it absorbed."""
    synopsis = (synopsis or "").strip()
    sids = [s for s in (sids or []) if s]
    threads = doc.setdefault("threads", [])
    if source:
        for thread in threads:
            (thread.get("summaries") or {}).pop(source, None)
            thread["chapters"] = [c for c in (thread.get("chapters") or []) if c != source]
            cast = thread.get("chapter_cast") or {}
            cast.pop(source, None)
            thread["chapter_cast"] = cast
            thread["characters"] = list(dict.fromkeys(s for ids in cast.values() for s in ids))
        threads[:] = [t for t in threads if t.get("chapters") or t.get("summaries")]
    if not synopsis or not carry_plot:
        return
    incoming = set(sids)
    best, best_score = None, 0.0
    for thread in threads:
        if series_name and thread.get("series") and thread.get("series") != series_name:
            continue
        have = set(thread.get("characters") or [])
        if not have or not incoming:
            continue
        score = len(have & incoming) / len(have | incoming)
        if score > best_score:
            best, best_score = thread, score
    share = set(best.get("characters") or []) & incoming if best else set()
    if best is None or best_score < 0.34 or not share:
        best = {"id": _next_pid(threads), "status": "open", "series": series_name or "",
                "characters": [], "chapters": [], "summaries": {}, "chapter_cast": {}}
        threads.append(best)
    if series_name:
        best["series"] = series_name
    best.setdefault("summaries", {})[source or "?"] = synopsis[:500]
    best.setdefault("chapter_cast", {})[source or "?"] = list(sids)
    if source and source not in best["chapters"]:
        best["chapters"].append(source)
    best["characters"] = list(dict.fromkeys(s for ids in best["chapter_cast"].values() for s in ids))
    best["status"] = "open"
    latest = [best["summaries"][c] for c in best["chapters"] if best["summaries"].get(c)]
    best["summary"] = " ".join(latest[-2:])


def refresh_plot(doc):
    """Short derived synopsis for anything that still reads plot_so_far. Threads are the record."""
    bits = []
    for thread in doc.get("threads") or []:
        text = (thread.get("summary") or "").strip()
        if text:
            who = ", ".join(thread.get("characters") or []) or "unknown"
            bits.append(f"{thread.get('id', 'P?')} ({who}): {text[:240]}")
    doc["plot_so_far"] = " ".join(bits)[:1200]


def _recompute_people(doc):
    """Rebuild each series person's name, look and lines from the chapter records.

    A rerun replaces its book record first, so a corrected chapter drops a name that
    only the old record supported. A name kept only by addressed lines, or disagreed
    on by chapters, is not stored: that is how a swapped cast stops spreading.
    """
    facts = {}
    for book in doc.get("books") or []:
        for cid, sid in (book.get("linked") or {}).items():
            facts.setdefault(sid, []).append((book.get("source"), (book.get("people") or {}).get(cid) or {}))
    kept = []
    for person in doc.get("characters") or []:
        rows = facts.get(person.get("id")) or []
        if not rows:
            continue
        person["lines"] = sum(int(info.get("lines") or 0) for _, info in rows)
        person["seen_in"] = list(dict.fromkeys(src for src, _ in rows if src))[-40:]
        names = [info.get("name") for _, info in rows if info.get("name")]
        best, best_w = None, -1
        evidence = []
        looks = []
        for _, info in rows:
            evidence.extend(info.get("evidence") or [])
            if info.get("look"):
                looks.append(info["look"])
            w = evidence_weight(info.get("evidence"))
            if info.get("name") and w > best_w:
                best, best_w = info, w
        def stored_key(text):
            bare = " ".join(w for w in screenplay.name_key(text).split() if w not in screenplay._JOB_WORDS)
            return bare or screenplay.name_key(text)
        keys = {stored_key(n) for n in names}
        if best and best_w >= screenplay.WEIGHTS["introduced"]:
            person["name"] = best["name"]
        elif len(keys) == 1 and names and (len(next(iter(keys)).split()) >= 2 or len(names) >= 2):
            # One chapter is not enough for a single name. Two chapters that agree are.
            # Readers see the name without a job title; the chapter record keeps the full form.
            person["name"] = screenplay.display_name(max(names, key=len)) or max(names, key=len)
        else:
            person["name"] = None
        # "Hana" in a chapter with better evidence does not shorten "Yamada Hana".
        # Every name these chapters use must be part of the longest one.
        words = {n: set(stored_key(screenplay.display_name(n) or n).split()) for n in names}
        full = max(words, key=lambda n: len(words[n]), default=None)
        if full and len(words[full]) >= 2 and all(w <= words[full] for w in words.values()):
            person["name"] = screenplay.display_name(full) or full
        if best and best.get("look"):
            person["look"] = best["look"]
        elif looks and not person.get("look"):
            person["look"] = looks[0]
        if best and best.get("role"):
            person["role"] = best["role"]
        person["name_evidence"] = evidence[-12:]
        kept.append(person)
    doc["characters"] = sorted(kept, key=lambda p: (not p.get("name"), -int(p.get("lines") or 0), p["id"]))


def without_source(doc, source):
    """A copy of the registry as if this chapter had not been committed yet."""
    doc = json.loads(json.dumps(doc))
    doc["books"] = [b for b in doc.get("books") or [] if b.get("source") != source]
    _recompute_people(doc)
    return doc


def drop_book(path, source):
    """Remove one chapter from a saved registry and rebuild the people from what remains."""
    doc = load(path)
    if not doc or not source:
        return None
    doc = without_source(doc, source)
    save(path, doc)
    return doc


def update(doc, chapter_cast, lines=None, source="", links=None, plot="", tool="",
           crop_sigs=None, crop_files=None, crop_dir="", evidence=None,
           series_name="", carry_plot=True, author=""):
    """Merge one chapter's cast into the registry. Returns (doc, links_used).

    links may be passed in (from match_chapter); missing chapter IDs become new S-IDs.
    crop_sigs maps a chapter ID to signatures; crop_files maps it to JPEG paths to copy
    into crop_dir (the .series-cast directory). The same source replaces its earlier book
    entry instead of adding the lines again.
    """
    doc = json.loads(json.dumps(doc))  # deep copy
    lines = lines or {}
    crop_sigs = crop_sigs or {}
    crop_files = crop_files or {}
    people = {p["id"]: p for p in doc.get("characters") or [] if p.get("id")}
    links = dict(links or {})
    _undo_book(doc, people, source)

    order = sorted(chapter_cast or {}, key=lambda c: -lines.get(c, 0))
    for cid in order:
        c = chapter_cast[cid] or {}
        name = (c.get("name") or "").strip() or None
        look = (c.get("look") or "").strip()
        role = (c.get("role") or "").strip()
        # Skip totally empty extras with no lines. A crop is enough: a silent person
        # can still be recognized in a later chapter.
        if not name and not look and not crop_sigs.get(cid) and lines.get(cid, 0) < screenplay.MIN_CAST_LINES:
            continue
        sid = links.get(cid)
        if not sid:
            sid = _next_sid(list(people.values()))
            links[cid] = sid
            people[sid] = {
                "id": sid,
                "name": None,
                "look": "",
                "also_looks": [],
                "role": "",
                "aliases": [],
                "seen_in": [],
                "lines": 0,
            }
        p = people[sid]
        if name:
            nk = screenplay.name_key(name)
            if not p.get("name"):
                p["name"] = name
            elif screenplay.name_key(p["name"]) != nk and nk not in {
                screenplay.name_key(a) for a in p.get("aliases") or []
            }:
                # Keep the longer display form as canonical when one is a nickname.
                forms = screenplay.cluster_names([screenplay.name_key(p["name"]), nk])
                canon = forms.get(screenplay.name_key(p["name"])) or forms.get(nk)
                if canon == nk and len(name) > len(p["name"]):
                    if p["name"] not in (p.get("aliases") or []):
                        p.setdefault("aliases", []).append(p["name"])
                    p["name"] = name
                elif name not in (p.get("aliases") or []) and screenplay.name_key(p["name"]) != nk:
                    p.setdefault("aliases", []).append(name)
            alias_keys = {screenplay.name_key(a) for a in p.get("aliases") or []}
            if nk and nk != screenplay.name_key(p.get("name") or "") and nk not in alias_keys:
                # name_key form for search (resolve_names style)
                if name not in (p.get("aliases") or []) and name != p.get("name"):
                    p.setdefault("aliases", []).append(name)
        if look:
            if not p.get("look"):
                p["look"] = look
            elif look != p["look"] and look not in (p.get("also_looks") or []):
                # Keep a short history of alternate looks (outfit-independent traits may drift).
                p.setdefault("also_looks", []).append(look)
                p["also_looks"] = p["also_looks"][-5:]
        if role and (not p.get("role") or len(role) > len(p.get("role") or "")):
            p["role"] = role
        if source and source not in p.get("seen_in", []):
            p.setdefault("seen_in", []).append(source)
            p["seen_in"] = p["seen_in"][-40:]
        if series_name and series_name not in (p.get("series") or []):
            p.setdefault("series", []).append(series_name)
        p["lines"] = int(p.get("lines") or 0) + int(lines.get(cid, 0))
        if crop_dir:
            _attach_crops(p, crop_sigs.get(cid), crop_files.get(cid), crop_dir, doc.get("key"))

    doc["characters"] = sorted(people.values(), key=lambda p: (not p.get("name"), -int(p.get("lines") or 0), p["id"]))
    if source:
        chapter_people = {}
        for cid in links:
            c = chapter_cast.get(cid) or {}
            chapter_people[cid] = {
                "name": (c.get("name") or "").strip() or None,
                "look": (c.get("look") or "").strip(),
                "role": (c.get("role") or "").strip(),
                "lines": int(lines.get(cid, 0)),
                "evidence": (evidence or {}).get(cid) or [],
            }
            if c.get("hair_seen"):
                chapter_people[cid]["hair_seen"] = c["hair_seen"]
        doc.setdefault("books", []).append({
            "source": source,
            "date": datetime.date.today().isoformat(),
            "series": series_name,
            "author": author,
            "linked": links,
            "line_counts": {cid: int(lines.get(cid, 0)) for cid in links},
            "people": chapter_people,
        })
        doc["books"] = doc["books"][-200:]
        _recompute_people(doc)
    update_threads(doc, source, list(dict.fromkeys(links.values())), plot,
                   series_name=series_name, carry_plot=carry_plot)
    refresh_plot(doc)
    doc["date"] = datetime.date.today().isoformat()
    if tool:
        doc["tool"] = tool
    return doc, links


def reference_people(doc, limit=6):
    """Named, most-seen people who have a crop, then anyone else with a crop or a look."""
    people = [p for p in (doc.get("characters") or []) if p.get("crops") or p.get("look") or p.get("name")]
    people.sort(key=lambda p: (not p.get("crops"), not p.get("name"), -int(p.get("lines") or 0)))
    return people[:limit]


def prior_prompt_block(doc, limit=6, with_images=False, series_name="", carry_plot=True):
    """Text block listing known series people for the vision model's window context."""
    people = reference_people(doc, limit)
    threads = []
    if carry_plot:
        threads = [t for t in (doc.get("threads") or []) if t.get("summary")
                   and (not series_name or t.get("series") in ("", series_name))]
    if not people and not threads:
        return ""
    lines = [
        "People known from earlier chapters in this series. Match them by the reference images "
        "(hair, face, build, fixed accessories — not clothes) when those images follow, and by "
        "the lasting traits below otherwise. If a known person is visibly on the page, include "
        "them in characters even if they are silent and unnamed. Reuse those traits in "
        "cast_updates and report name_evidence when a name is printed. Track them with normal "
        "chapter appearance IDs (C1, C2...). Do not invent story that is not on these pages. "
        "Reference images are not pages: do not transcribe them."
        if with_images else
        "People known from earlier chapters in this series. If someone on the page matches "
        "these lasting looks (hair, face, build, fixed accessories — not clothes), include "
        "them in characters even if they are silent and unnamed. Reuse those traits in "
        "cast_updates and report name_evidence when a name is printed. Track them with normal "
        "chapter appearance IDs (C1, C2...). Do not invent story that is not on these pages."
    ]
    for p in people:
        label = p.get("name") or p["id"]
        bits = [b for b in (p.get("look"), p.get("role")) if b]
        aliases = [a for a in (p.get("aliases") or []) if a and a != p.get("name")]
        if aliases:
            bits.append("also called: " + ", ".join(aliases[:4]))
        if p.get("crops"):
            bits.append("reference image follows")
        lines.append(f"- {p['id']} {label}: " + ("; ".join(bits) if bits else "no description yet"))
    if threads:
        lines.append("Plot threads from earlier chapters (context only; do not continue a thread "
                     "that these pages do not show):")
        for thread in threads[-limit:]:
            who = ", ".join(thread.get("characters") or []) or "unknown"
            lines.append(f"- {thread.get('id', 'P?')} ({who}), chapters {', '.join(thread.get('chapters') or [])}: "
                         f"{(thread.get('summary') or '')[:400]}")
    return "\n".join(lines)


COMPARE_PROMPT = (
    "Two head-and-hair crops from a black-and-white comic. Are they the same person? "
    "Compare hairstyle, face, and fixed accessories such as glasses. Ignore clothes and "
    "ignore how close the crop is. Reply with JSON only: "
    '{"same": true or false, "why": "one short phrase"}'
)


def same_person(call, first, second):
    """Ask call(messages, max_tokens) whether two head crops are one person.

    first and second are JPEG bytes or PIL images. A missing or unreadable answer is
    False: a failed comparison must not link anyone. Returns (same, why)."""
    def jpeg(image):
        if isinstance(image, (bytes, bytearray)):
            return bytes(image)
        return jpeg_bytes(image, edge=192, quality=80)
    messages = [{"role": "user", "content": [
        {"type": "text", "text": COMPARE_PROMPT},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg(first)).decode()}},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg(second)).decode()}},
    ]}]
    try:
        text, _usage, _dt = call(messages, 200)
        data = json.loads(text[text.find("{"):text.rfind("}") + 1])
    except Exception:
        # A down server or a non-JSON answer must not link anyone, and must not
        # throw away the chapter that was already read.
        return False, "comparison unanswered"
    return bool(data.get("same")) is True and data.get("same") is True, str(data.get("why") or "")


def comparison_candidates(name, title, people, limit=4):
    """People a crop comparison is allowed to ask about.

    A shared name word, or a title that contains the stored name, is required.
    Comparing one face with every person by that author is what produced the
    false matches. Returns at most limit people."""
    tokens = set((screenplay.name_key(name) or "").split())
    tokens |= set((screenplay.name_key(title) or "").split())
    tokens = {t for t in tokens if len(t) >= 3}
    if not tokens:
        return []
    scored = []
    for person in people or []:
        forms = _name_forms(person)
        shared = tokens & {word for form in forms for word in form.split()}
        title_hit = any(form and form in (screenplay.name_key(title) or "") for form in forms)
        if shared or title_hit:
            scored.append((len(shared) + int(title_hit), person))
    scored.sort(key=lambda item: (-item[0], item[1].get("id") or ""))
    return [person for _, person in scored[:limit]]


def compare_sets(call, left, right):
    """Ask about up to three crops on each side. Returns the vote list, not a link."""
    votes = []
    for a in (left or [])[:3]:
        for b in (right or [])[:3]:
            same, why = same_person(call, a, b)
            votes.append({"same": same, "why": why})
    return votes


def print_comparisons(folder, url=None, model=None, key_file=None):
    """Print crop-comparison pairs for a folder. Writes nothing.

    Without --url and --model, prints the pairs that would be sent. With them,
    also prints the model's vote on up to three crops per person. A vote is not
    a link: a matching name, title or story event is still required."""
    import screenplay
    sp = os.path.join(folder, sidecar.SCREENPLAY_DIR)
    if not os.path.isdir(sp):
        raise SystemExit(f"no {sp}")
    call = None
    if url and model:
        key = ""
        if key_file:
            key = open(key_file).read().strip()
        elif os.environ.get("LEMONADE_API_KEY"):
            key = os.environ["LEMONADE_API_KEY"]
        args = type("A", (), {"url": url, "model": model, "key": key, "temperature": 0,
                              "timeout": 180, "json_mode": False, "thinking": None})()
        call = lambda messages, limit: screenplay.chat(args, messages, limit)
    known = []
    for name in sorted((n for n in os.listdir(sp) if n.endswith(".json")), key=_natural_name):
        path = os.path.join(sp, name)
        try:
            with open(path) as f:
                summary = json.load(f)
        except (OSError, ValueError):
            continue
        source = summary.get("source") or (os.path.splitext(name)[0] + ".cbz")
        cbz = os.path.join(folder, os.path.basename(source))
        crops, _sigs = _crops_for_saved_chapter(folder, source, summary.get("pages") or [])
        title = next((p.get("chapter_title") for p in summary.get("pages") or [] if p.get("chapter_title")), "")
        cast = summary.get("raw_cast") or summary.get("cast") or {}
        for cid, person in cast.items():
            chapter_name = (summary.get("cast") or {}).get(cid, {}).get("name") or person.get("name")
            candidates = comparison_candidates(chapter_name, title, known)
            images = (crops.get(cid) or [])[:3]
            for other in candidates:
                row = {"chapter": os.path.basename(source), "id": cid, "name": chapter_name,
                       "against": other.get("id"), "against_name": other.get("name"),
                       "crops": len(images), "stored_crops": len(other.get("_images") or [])}
                if call and images and other.get("_images"):
                    row["votes"] = compare_sets(call, images, other["_images"])
                else:
                    row["votes"] = None
                print(json.dumps(row, ensure_ascii=False))
            if images:
                known.append({"id": f"{os.path.basename(source)}:{cid}", "name": chapter_name,
                              "look": person.get("look"), "_images": images})


def reference_images(doc, root, limit=6, edge=160):
    """JPEG reference crops to send beside the prompt. root is the .series-cast directory."""
    out = []
    for person in reference_people(doc, limit):
        rel = next((r for r in (person.get("crops") or []) if os.path.isfile(os.path.join(root, r))), None)
        if not rel:
            continue
        label = person.get("name") or "unnamed"
        out.append({
            "id": person["id"],
            "label": (f"REFERENCE IMAGE (not a page to transcribe) {person['id']} {label}: "
                      "match this hair and face, not the clothes."),
            "b64": base64.b64encode(jpeg_bytes(Image.open(os.path.join(root, rel)), edge)).decode(),
        })
    return out


def apply_series_names(chapter_cast, doc, links, fill=False):
    """Overlay series canonical names onto linked chapter cast entries (copy). With fill, a
    name the chapter already has is kept."""
    chapter_cast = json.loads(json.dumps(chapter_cast or {}))
    by_id = {p["id"]: p for p in doc.get("characters") or []}
    for cid, sid in (links or {}).items():
        if cid not in chapter_cast or sid not in by_id:
            continue
        person = by_id[sid]
        chapter_cast[cid]["series_id"] = sid
        if person.get("name") and not (fill and chapter_cast[cid].get("name")):
            chapter_cast[cid]["name"] = person["name"]
        if person.get("role") and not chapter_cast[cid].get("role"):
            chapter_cast[cid]["role"] = person["role"]
    return chapter_cast


def stamp_pages(pages, links):
    """Write series_id onto every panel and line whose chapter ID was linked. Copy."""
    pages = json.loads(json.dumps(pages or []))
    for page in pages:
        for pan in page.get("panels") or []:
            sids = []
            raw_ids = pan.get("character_ids") or [screenplay.base_id(c) for c in pan.get("characters") or []]
            for cid in raw_ids:
                if cid and links.get(cid):
                    sids.append(links[cid])
            if sids:
                pan["series_ids"] = list(dict.fromkeys((pan.get("series_ids") or []) + sids))
            for line in pan.get("dialogue") or []:
                cid = screenplay.base_id(line.get("speaker_id") or line.get("speaker"))
                if cid and links.get(cid):
                    line["series_id"] = links[cid]
    return pages


def chapter_crops(cbz, magi_by_page, pages, limit_per_id=3):
    """{chapter_id: [head Image, ...]} from Magi boxes the screenplay mapped to that ID.

    Without a letter map or a Magi record, that page contributes nothing: a box is not
    assigned to a person by guesswork."""
    import zipfile

    zf = zipfile.ZipFile(cbz)
    by_label = {screenplay.page_label(n): n for n in screenplay.list_pages(zf)}
    found = {}
    for page in pages or []:
        label = str(page.get("page"))
        rec = (magi_by_page or {}).get(label)
        name = by_label.get(label)
        if not rec or not name:
            continue
        who = {str(letter): screenplay.base_id(cid) for letter, cid in (page.get("people") or {}).items()}
        boxes = (rec.get("detections") or {}).get("characters") or []
        try:
            im = Image.open(io.BytesIO(zf.read(name))).convert("RGB")
        except (OSError, ValueError):
            continue
        for letter, indexes in screenplay.magi_people(rec).items():
            cid = who.get(letter)
            if not cid:
                continue
            best, area = None, 0
            for j in indexes:
                if j >= len(boxes):
                    continue
                box = _box(boxes[j])
                size = (box[2] - box[0]) * (box[3] - box[1])
                if size > area:
                    best, area = box, size
            if not best or area < 400:
                continue
            crop = head_image(im, best)
            if crop is not None:
                found.setdefault(cid, []).append(crop)
    for cid, crops in list(found.items()):
        if len(crops) > limit_per_id:
            pick = [0, len(crops) // 2, len(crops) - 1][:limit_per_id]
            found[cid] = [crops[i] for i in pick]
    return found


def write_chapter_record(out_dir, crops, links, sigs, evidence=None, conflicts=None):
    """Save this chapter's head crops and the link/signature record screenplay leaves behind."""
    rels = {}
    for cid, images in (crops or {}).items():
        rels[cid] = []
        for i, im in enumerate(images, 1):
            rel = os.path.join("series-crops", f"{cid}-{i}.jpg")
            write_bytes(os.path.join(out_dir, rel), jpeg_bytes(im, edge=192, quality=80))
            rels[cid].append(rel)
    record = {"links": links or {}, "sigs": sigs or {}, "crops": rels,
              "evidence": evidence or {}, "conflicts": conflicts or []}
    sidecar.write(os.path.join(out_dir, "series_links.json"), json.dumps(record) + "\n")
    return record


def chapter_from_summary(summary, source=""):
    """(cast, lines_estimate, plot) from a finished summary.json / screenplay sidecar."""
    cast = summary.get("cast") or summary.get("raw_cast") or {}
    # Prefer real line counts when pages are present.
    pages = summary.get("pages")
    if pages:
        lines = screenplay.line_counts(pages)
    else:
        lines = {cid: 0 for cid in cast}
    plot = ((summary.get("index") or {}).get("synopsis") or summary.get("story_so_far") or "").strip()
    return cast, lines, plot, source or summary.get("source") or ""


def _natural_name(name):
    parts = re.split(r"(\d+)", name.casefold())
    return [(int(p) if p.isdigit() else p) for p in parts]


def _crops_for_saved_chapter(folder, source, pages):
    """Head crops from the CBZ and its .magiv sidecar, if both are beside folder."""
    cbz = os.path.join(folder, os.path.basename(source))
    magi_path = sidecar.paths(cbz)["magiv"]
    if not (os.path.isfile(cbz) and os.path.isfile(magi_path)):
        return {}, {}
    try:
        with open(magi_path) as f:
            magi = {str(r["page"]): r for r in sidecar.magi_pages(json.load(f))}
    except (OSError, ValueError):
        return {}, {}
    crops = chapter_crops(cbz, magi, pages)
    sigs = {cid: [signature(im) for im in images] for cid, images in crops.items()}
    return crops, sigs


def apply_review(pages, cast, links, conflicts):
    """Drop a blocked link and keep that name out of the registry.

    The possible series ID is recorded. The person is not registered under the
    disputed name, so a later chapter can still match the unblocked one.
    """
    assigned = {cid: c.get("name") for cid, c in (cast or {}).items()
                if isinstance(c, dict) and c.get("name")}
    blocked = screenplay.review_ids(pages, assigned)
    links = dict(links or {})
    safe = {}
    for cid, person in (cast or {}).items():
        if cid not in blocked:
            safe[cid] = person
            continue
        conflicts.append({"chapter_id": cid, "series_id": links.pop(cid, None),
                          "name": assigned.get(cid), "reason": "review: " + blocked[cid]})
        if isinstance(person, dict):
            safe[cid] = dict(person, name=None)
    return safe, links


def _saved_author(folder, summary, source):
    """author_key of a saved chapter: recorded in it, or read from its CBZ if that is here."""
    if summary.get("author") is not None:
        return summary["author"]
    cbz = os.path.join(folder, os.path.basename(source))
    if not os.path.isfile(cbz):
        return ""
    import comicinfo
    return author_key(comicinfo.current(comicinfo.read(cbz)))


def match_saved(doc, folder, summary, source, display, author, crop_dir=None):
    """Link one finished chapter that was read without this registry. Returns
    (cast, lines, links, sigs, crop_files, conflicts) for update()."""
    # Prefer raw_cast (IDs + looks + full names); fall back to cast.
    cast = summary.get("raw_cast") or summary.get("cast") or {}
    # A name the second pass recovered (cast_links.py) is not evidence for a link.
    cast = {cid: dict(c, name=None) if isinstance(c, dict) and c.get("name_from") else c for cid, c in cast.items()}
    pages = summary.get("pages") or []
    lines = screenplay.line_counts(pages) if pages else {cid: 0 for cid in cast}
    crops, sigs = _crops_for_saved_chapter(folder, source, pages)
    conflicts = []
    links = match_chapter(doc, cast, lines, crop_sigs=sigs, series_name=display, conflicts=conflicts,
                          author=author)
    cast, links = apply_review(pages, cast, links, conflicts)
    files = {}
    if crop_dir and crops:
        tmp = os.path.join(crop_dir, ".rebuild-tmp")
        record = write_chapter_record(tmp, crops, links, sigs)
        files = {cid: [os.path.join(tmp, rel) for rel in rels] for cid, rels in record["crops"].items()}
    return cast, lines, links, sigs, files, conflicts


def absorb_saved(doc, folder, display, tool="", crop_dir=None, write_back=False, skip=(), accept=None):
    """Add each finished chapter in folder/.screenplay that doc lacks, in chapter order.

    Returns (doc, number added). accept(summary) False leaves a chapter out (flagged, for
    example). With write_back, each added chapter gets its series IDs and the names it was
    missing; a name it already has is kept."""
    sp = os.path.join(folder, sidecar.SCREENPLAY_DIR)
    if not os.path.isdir(sp):
        return doc, 0
    added = 0
    for name in sorted((f for f in os.listdir(sp) if f.endswith(".json") and not f.startswith(".")),
                       key=_natural_name):
        path = os.path.join(sp, name)
        try:
            with open(path) as f:
                summary = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(summary, dict) or (accept and not accept(summary)):
            continue
        source = summary.get("source") or (os.path.splitext(name)[0] + ".cbz")
        if source in skip or any(b.get("source") == source for b in doc.get("books") or []):
            continue
        author = _saved_author(folder, summary, source)
        cast, lines, links, sigs, files, conflicts = match_saved(
            doc, folder, summary, source, display, author, crop_dir)
        doc.setdefault("conflicts", []).extend(dict(c, source=source) for c in conflicts)
        plot = ((summary.get("index") or {}).get("synopsis") or "").strip()
        doc, links = update(doc, cast, lines=lines, source=source, links=links, plot=plot, tool=tool,
                            crop_sigs=sigs, crop_files=files, crop_dir=crop_dir or "",
                            series_name=display, author=author)
        added += 1
        if write_back:
            summary["pages"] = stamp_pages(summary.get("pages") or [], links)
            for key in ("cast", "raw_cast"):
                if summary.get(key):
                    summary[key] = apply_series_names(summary[key], doc, links, fill=True)
            _write_saved(folder, path, summary)
    return doc, added


def not_flagged(summary):
    return not (summary.get("content_check") or {}).get("flagged")


def rebuild_from_screenplays(folder, key=None, series_name="", tool="", crop_dir=None, write_back=False,
                             accept=None):
    """Build a series-cast registry from .screenplay/*.json under folder (chapter order).

    Useful after a library already has per-chapter screenplays and you want cross-chapter
    IDs without rerunning the vision model. Returns the new document (not written). See
    absorb_saved for write_back and accept.
    """
    display = series_name or os.path.basename(os.path.abspath(folder))
    doc = empty(display, key or sanitize_key(display))
    if tool:
        doc["tool"] = tool
    return absorb_saved(doc, folder, display, tool=tool, crop_dir=crop_dir, write_back=write_back,
                        accept=accept)[0]


def _write_saved(folder, path, summary):
    """Rewrite one earlier chapter's screenplay (and its Markdown), and note both files so
    the batch uploads them with the next book."""
    sidecar.write(path, json.dumps(summary, indent=1, ensure_ascii=False))
    md = os.path.splitext(path)[0] + ".md"
    rels = [os.path.relpath(path, folder)]
    if os.path.isfile(md):
        with open(md) as f:
            old = f.read()
        body = screenplay.markdown(summary.get("pages") or [], summary)
        marker = "\n## Tags found only likely"
        sidecar.write(md, body + (old[old.index(marker):] if marker in old else ""))
        rels.append(os.path.relpath(md, folder))
    note = os.path.join(folder, SERIES_DIR, "pending-uploads.txt")
    prev = []
    if os.path.isfile(note):
        with open(note) as f:
            prev = f.read().splitlines()
    sidecar.write(note, "\n".join(dict.fromkeys(prev + rels)) + "\n")


def _unnamed_label(text, cid):
    s = str(text or "")
    return bool(cid) and (s == cid or s.startswith(cid + " ") or s.startswith(cid + "(") or s.startswith(cid + "?"))


def _name_labels(summary, id_name):
    """Put a person's name on the panels and lines that only have their chapter ID."""
    changed = False
    for page in summary.get("pages") or []:
        for pan in page.get("panels") or []:
            relabeled = []
            for raw in pan.get("characters") or []:
                cid = screenplay.base_id(raw)
                if cid in id_name and _unnamed_label(raw, cid):
                    relabeled.append(id_name[cid])
                    changed = True
                else:
                    relabeled.append(raw)
            pan["characters"] = relabeled
            for line in pan.get("dialogue") or []:
                cid = screenplay.base_id(line.get("speaker_id") or "")
                if cid in id_name and _unnamed_label(line.get("speaker"), cid):
                    line["speaker"] = id_name[cid]
                    changed = True
    return changed


def rename_saved(summary, renamed, how="volume"):
    """Give people in a saved chapter other names ({chapter ID: name, or None to take it away}): in the
    cast, on the panels and lines, and in the descriptions. The name is marked as settled from
    the whole volume, so it is not taken for one printed in this chapter."""
    casts = [summary.get(key) or {} for key in ("cast", "raw_cast")]
    was = {cid: {c[cid]["name"] for c in casts if (c.get(cid) or {}).get("name")} for cid in renamed}
    label = {cid: name or screenplay.label_for(cid, {}, casts[1] or casts[0]) for cid, name in renamed.items()}
    swap = {}
    for cid, old in was.items():
        for name in old:
            for form in (name, name.upper(), screenplay.reader_name(name)):
                swap[form] = renamed[cid] or cid
    found = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(n) for n in sorted(swap, key=len, reverse=True)) + r")(?!\w)"
                       ) if swap else None
    for page in summary.get("pages") or []:
        for pan in page.get("panels") or []:
            shown, ids = pan.get("characters") or [], pan.get("character_ids") or []
            if len(shown) == len(ids):
                pan["characters"] = [label.get(cid, text) for text, cid in zip(shown, ids)]
            for line in pan.get("dialogue") or []:
                cid = screenplay.base_id(line.get("speaker_id") or "")
                if cid in label:
                    line["speaker"] = label[cid]
            if found and pan.get("description"):
                pan["description"] = found.sub(lambda m: swap[m.group(0)], pan["description"])
    for cast in casts:
        for cid, name in renamed.items():
            if isinstance(cast.get(cid), dict):
                cast[cid].update(name=name, name_from=how)


def relink_saved(folder, book, names, renamed=None, whole=None):
    """Write a chapter's series IDs again after the second pass changed them, and the names it
    recovered ({chapter ID: name}), which stay marked as recovered. renamed: see rename_saved();
    whole: the same, for two IDs that turned out to be one person."""
    sp = os.path.join(folder, sidecar.SCREENPLAY_DIR)
    path = os.path.join(sp, os.path.splitext(os.path.basename(book["source"]))[0] + ".json")
    with open(path) as f:
        summary = json.load(f)
    if renamed:
        rename_saved(summary, renamed)
    if whole:
        rename_saved(summary, whole, "whole name")
    for page in summary.get("pages") or []:
        for pan in page.get("panels") or []:
            pan.pop("series_ids", None)
    summary["pages"] = stamp_pages(summary.get("pages") or [], book["linked"])
    for key in ("cast", "raw_cast"):
        for cid, person in (summary.get(key) or {}).items():
            if book["linked"].get(cid):
                person["series_id"] = book["linked"][cid]
            if cid in names and not person.get("name"):
                person.update(name=names[cid], name_from="second pass")
            person["called"] = [{k: r[k] for k in ("name", "kind", "by", "quote")}
                                for r in book.get("called") or [] if r["who"] == cid]
    _name_labels(summary, names)
    _write_saved(folder, path, summary)


def backfill_saved(folder, doc):
    """Write a newly learned name onto earlier screenplays that already linked that series ID.

    The chapter being read is stamped by the caller. This only fills a name that was missing,
    and the series_id already on the page, so a person recognized later is named in the
    chapters they already appeared in."""
    sp = os.path.join(folder, sidecar.SCREENPLAY_DIR)
    if not os.path.isdir(sp):
        return 0
    named = {p["id"]: p["name"] for p in (doc.get("characters") or []) if p.get("id") and p.get("name")}
    if not named:
        return 0
    changed_n = 0
    for filename in os.listdir(sp):
        if not filename.endswith(".json") or filename.startswith("."):
            continue
        path = os.path.join(sp, filename)
        try:
            with open(path) as f:
                summary = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(summary, dict):
            continue
        changed = False
        id_name = {}
        for cast_key in ("cast", "raw_cast"):
            for cid, person in (summary.get(cast_key) or {}).items():
                if not isinstance(person, dict):
                    continue
                sid = person.get("series_id")
                if sid in named and not person.get("name"):
                    person["name"] = named[sid]
                    changed = True
                if person.get("series_id") and person.get("name"):
                    id_name[cid] = person["name"]
        changed = _name_labels(summary, id_name) or changed
        if not changed:
            continue
        _write_saved(folder, path, summary)
        changed_n += 1
    return changed_n


def repair_screenplay(path, write=False):
    """Re-resolve names in one screenplay from its own lines and synopsis.

    A printed card locks the ID. A synopsis job-word names the one unnamed ID with
    that role. Returns {id: (old name, new name)} for names that would change.
    Writes nothing unless write is true. Does not call the vision model."""
    import screenplay
    with open(path) as f:
        summary = json.load(f)
    raw = summary.get("raw_cast") or summary.get("cast") or {}
    pages = screenplay.infer_name_evidence(summary.get("pages") or [])
    assigned, report = screenplay.resolve_names(pages)
    synopsis = ((summary.get("index") or {}).get("synopsis") or summary.get("story_so_far") or "")
    assigned, notes = screenplay.align_synopsis(assigned, raw, synopsis)
    changed = {}
    cast = summary.get("cast") or {}
    for cid, person in list(raw.items()):
        new = assigned.get(cid)
        old = (cast.get(cid) or person).get("name")
        if new and screenplay.name_key(old) != new:
            changed[cid] = (old, new)
    if write and changed:
        for cid, (_old, new) in changed.items():
            raw[cid]["name"] = new
            if cid in cast:
                cast[cid]["name"] = new
        old_ids = {}
        for cid, person in {**raw, **cast}.items():
            if isinstance(person, dict) and person.get("name"):
                old_ids[screenplay.name_key(person["name"])] = cid
        for page in summary.get("pages") or []:
            for pan in page.get("panels") or []:
                relabeled = []
                for raw_label in pan.get("characters") or []:
                    cid = screenplay.base_id(raw_label) or old_ids.get(screenplay.name_key(raw_label))
                    relabeled.append(assigned[cid] if cid in assigned else raw_label)
                pan["characters"] = relabeled
                for line in pan.get("dialogue") or []:
                    cid = (screenplay.base_id(line.get("speaker_id"))
                           or old_ids.get(screenplay.name_key(line.get("speaker"))))
                    if cid in assigned:
                        line["speaker"] = assigned[cid]
                        line["speaker_id"] = cid
        summary["cast"] = cast or raw
        summary["raw_cast"] = raw
        summary["name_repair"] = {"assigned": assigned,
                                  "changed": {k: list(v) for k, v in changed.items()},
                                  "role_matches": notes}
        sidecar.write(path, json.dumps(summary, indent=1, ensure_ascii=False))
    return changed


def metadata_for_book(cbz):
    """(fields, key, display_name) for a CBZ from its ComicInfo.xml and path."""
    import comicinfo

    fields = comicinfo.current(comicinfo.read(cbz))
    key, display = series_key_from_fields(fields, cbz)
    return fields, key, display
