"""What is known about one person's sex, and finding one person who was given two IDs.

A reader model guesses sex from hair, build and clothes: a short-haired woman became "male" on
the next page, and that guess then kept the two IDs apart in every later step. So a sex counts
only with a reason the page shows (the body, or words such as "he" or "sister"), the reasons
of the whole chapter are weighed together, and a look never states one that is not supported.

IDs that may be one person are then compared by picture. A model alone accepts too many
strangers for that (3 of 24 pairs in a test), so code decides who is compared at all: never in one
panel together, hair that does not clash, no body evidence against it. Both orders of the
two pictures must give the same answer.

Hair is also looked at without a model. The reader's words for it come from one panel, sometimes from the
other person in it: one chapter had two women's hair the wrong way round. Black hair is solid ink, so each
detected head says dark or not (hair_votes), and all heads of one person together outweigh the words.
Not dark is anything from white to a gray tone: it tells two people apart, but does not say that "dark
hair" is wrong.
"""
import base64
import io
import re
import zipfile

import screenplay

_SEX = {"female": "female", "woman": "female", "girl": "female", "lady": "female",
        "male": "male", "man": "male", "boy": "male", "guy": "male"}
_BODY = {"female": re.compile(r"\b(?:breasts?|bust|busty|cleavage|bosom)\b", re.I),
         "male": re.compile(r"\b(?:beard(?:ed)?|mustache|moustache|goatee|stubble)\b", re.I)}
_NOT_BODY = re.compile(r"\b(?:hair\w*|uniform|cloth\w*|shirt|dress|skirt|suit|trousers|pants|outfit|wearing|wears|slim|"
                       r"slender|athletic|muscular|build|face|facial|look\w*|appear\w*)\b", re.I)
_SHOWN = re.compile(r"\b(?:genital\w*|chest|pregnan\w*)\b", re.I)
_CLOTHES = re.compile(r"\b(?:uniform|cloth(?:es|ing)|shirt|blouse|dress|skirt|suit|jacket|coat|sweater|hoodie|trousers|pants|"
                      r"shorts|apron|tie|outfit|costume)\b", re.I)
_LASTING = re.compile(r"\b(?:hair\w*|eyes?|face|glasses|build|skin|scar|mole|fangs?|freckles|breasts?|bust|beard)\b", re.I)
_EMPTY = {"", "a", "an", "the", "young", "adult", "appearance", "character", "figure", "person", "student", "young adult"}

SAME_PROMPT = """Two pictures from one comic. Each shows one tracked person in one to three views, side by side. The
person may have been given two numbers by mistake. Are they the same person drawn in different panels, or two people?
Compare the drawing of the hair (outline, fringe, length, how it is tied, light or dark), the face, glasses, and the
body (build, bust, beard). Clothes, pose, expression and closeness do not matter, and neither does whether hair or
clothes seem to fit a man or a woman. Many characters look alike: say same only if nothing in the hair, face or body
differs and there is something particular they share.
Reply with JSON only: {"differs": "<what differs, or nothing>", "shares": "<the particular thing they share>", "same": true or false}"""
MAX_PAIRS = 6
MAX_OVERLAP = 0.3


def clean_look(look):
    """A look without clothes and without a sex: those are kept apart, with their reasons."""
    out = []
    for part in re.split(r"\s*[,;]\s*", look or ""):
        if _CLOTHES.search(part) and not _LASTING.search(part):
            continue
        part = " ".join(w for w in part.split() if w.strip("().").casefold() not in _SEX)
        if part.casefold().strip(" .") not in _EMPTY:
            out.append(part)
    return ", ".join(out)


def note_sex(person, sex, shown_by, why=""):
    """Record one report of a sex. A guess from hair, build or clothes is not recorded."""
    sex, shown_by = _SEX.get(str(sex or "").strip().casefold()), str(shown_by or "").strip().casefold()
    why = str(why or "")
    if not sex or shown_by not in ("body", "words"):
        return
    if shown_by == "body" and _NOT_BODY.search(why) and not (_BODY[sex].search(why) or _SHOWN.search(why)):
        return
    person.setdefault("sex_seen", []).append({"sex": sex, "by": shown_by, "why": why[:120]})


def note_look(person, look):
    """What a look says about the body is a report too. Its bare "male" or "female" is not."""
    said = [sex for sex, words in _BODY.items() if words.search(look or "")]
    if len(said) == 1:
        note_sex(person, said[0], "body", look)


def settle_sex(person):
    """(sex, "body" or "words") from all reports, or (None, None) when they do not settle it. The
    body outweighs words, which are easily given to the wrong person in the panel."""
    for by in ("body", "words"):
        n = {s: sum(1 for r in person.get("sex_seen") or [] if (r["sex"], r["by"]) == (s, by)) for s in ("female", "male")}
        most, least = sorted(n, key=lambda s: -n[s])
        if n[most] and n[most] >= 2 * n[least]:
            return most, by
        if n[most]:
            return None, None
    return None, None


def described(person):
    """The look for a reader or a model, with the sex when it is supported."""
    sex, _ = settle_sex(person)
    return ", ".join(x for x in (sex, person.get("look")) if x)


# Family names that end like a woman's given name.
_FAMILY_KO = {"KANEKO", "MASUKO", "KAMIKO"}


def name_is_hers(name):
    """True for one word that is a woman's given name by its ending (Hanako; not Akihiko or Kaneko). It
    only ever speaks against giving that name to a man."""
    word = screenplay.name_key(name)
    return bool(re.fullmatch(r"[A-Z]+KO", word)) and len(word) > 3 and not word.endswith("HIKO") and word not in _FAMILY_KO


INK = 70           # a pixel darker than this is ink
DARK_HEAD = 0.12   # a head with this much ink where the hair is has black hair
LIGHT_HEAD = 0.05  # and one with less than this has not; between them it does not count
MIN_HEADS = 5
PAPER = 190        # the lightest fifth of a head is brighter than this, except in a dark scene
CLEAR = 2.5        # how many heads must say one thing for each that says the other


def _ink(head):
    """How much of the hair part of a head crop is solid ink, 0 to 1."""
    from PIL import Image
    gray = head.convert("L")
    w, h = gray.size
    gray = gray.crop((int(w * 0.12), int(h * 0.03), max(int(w * 0.88), 1), max(int(h * 0.45), 1)))
    pixels = gray.resize((64, 40), Image.Resampling.BOX).tobytes()
    return sum(v < INK for v in pixels) / len(pixels)


def _dim(head):
    """True in a dark scene, where even paper-white skin is shaded and any hair looks black."""
    from PIL import Image
    pixels = sorted(head.convert("L").resize((32, 32), Image.Resampling.BOX).tobytes())
    return pixels[int(len(pixels) * 0.8)] < PAPER


def hair_votes(cbz, magi, pages):
    """{ID: {"dark": heads, "light": heads}} from the boxes the reader mapped to an ID. Small boxes and
    those that share much of their area with someone else's do not count."""
    import series_cast
    from PIL import Image
    votes = {}
    with zipfile.ZipFile(cbz) as zf:
        names = {screenplay.page_label(n): n for n in screenplay.list_pages(zf)}
        for page in pages:
            rec, name = magi.get(str(page.get("page"))), names.get(str(page.get("page")))
            who = {letter: screenplay.base_id(cid) for letter, cid in (page.get("people") or {}).items()}
            if not rec or not name or not any(who.values()):
                continue
            boxes = [screenplay._box(b) for b in rec["detections"].get("characters") or []]
            try:
                im = Image.open(io.BytesIO(zf.read(name))).convert("L")
            except (OSError, ValueError):
                continue
            for letter, indexes in screenplay.magi_people(rec).items():
                for j in indexes if who.get(letter) else ():
                    if j >= len(boxes):
                        continue
                    x1, y1, x2, y2 = boxes[j]
                    if (min(x2 - x1, y2 - y1) < 0.08 * im.width
                            or _overlap(boxes[j], [o for k, o in enumerate(boxes) if k != j]) > MAX_OVERLAP):
                        continue
                    head = series_cast.head_image(im, boxes[j])
                    if head is None or _dim(head):
                        continue
                    ink = _ink(head)
                    row = votes.setdefault(who[letter], {"dark": 0, "light": 0})
                    if ink >= DARK_HEAD:
                        row["dark"] += 1
                    elif ink <= LIGHT_HEAD:
                        row["light"] += 1
    return {cid: row for cid, row in votes.items() if any(row.values())}


def hair_tone(person):
    """"dark" or "light" (not dark) when the heads of this person clearly say so, "mixed" when they
    disagree (several people under one ID, usually), None when there are too few."""
    seen = (person or {}).get("hair_seen") or {}
    dark, light = int(seen.get("dark") or 0), int(seen.get("light") or 0)
    if dark + light < MIN_HEADS:
        return None
    if max(dark, light) < CLEAR * min(dark, light):
        return "mixed"
    return "dark" if dark > light else "light"


_FAIR_WORDS = re.compile(r"\b(?:(?:light|fair)[- ]colou?red|light|blonde?|white|silver)\b", re.I)
_DARK_WORDS = re.compile(r"\b(?:dark|black)(?:[- ]colou?red)?\b[ -]?", re.I)


def look_as_seen(person):
    """The look, with fair hair put right when the heads clearly show solid black. The other way round the
    words stay: hair in a gray tone is rightly called dark, and heads cannot tell it from pale hair."""
    import series_cast
    look = person.get("look")
    if hair_tone(person) != "dark" or series_cast._traits(look)[0] != {"fair"}:
        return look
    return _hair_words(look, lambda part: _FAIR_WORDS.sub("dark", part))


def look_to_compare(person):
    """The look without a hair color that the heads do not bear out: it may be someone else's, so it is no
    evidence for or against anyone."""
    import series_cast
    look, tone = person.get("look"), hair_tone(person)
    if tone == "mixed" or (tone == "light" and "dark" in series_cast._traits(look)[0]):
        return _hair_words(look, lambda part: _DARK_WORDS.sub("", _FAIR_WORDS.sub("", part)))
    return look


def _hair_words(look, change):
    """The look with change() applied to each part that is not about skin or eyes."""
    return "".join(part if re.search(r"\b(?:skin|eyes?)\b", part, re.I) else change(part)
                   for part in re.split(r"(\s*[,;]\s*)", look or ""))


def look_at_hair(cbz, magi, pages, cast):
    """Record what the heads show in cast ("hair_seen") and put the looks right. Returns the IDs whose
    look changed."""
    changed = []
    for cid, seen in hair_votes(cbz, magi, pages).items():
        if not isinstance(cast.get(cid), dict):
            continue
        cast[cid]["hair_seen"] = seen
        look = look_as_seen(cast[cid])
        if look != cast[cid].get("look"):
            cast[cid]["look"] = look
            changed.append(cid)
    return changed


def merge_into(cast, drop, keep):
    """Move what is known about drop to keep."""
    dropped, kept = cast.pop(drop, {}), cast.setdefault(keep, {})
    if dropped.get("hair_seen"):
        kept["hair_seen"] = {k: (kept.get("hair_seen") or {}).get(k, 0) + n for k, n in dropped["hair_seen"].items()}
    if dropped.get("look"):
        kept.setdefault("also_described_as", []).append(dropped["look"])
        kept.setdefault("look", dropped["look"])
    if dropped.get("role") and not kept.get("role"):
        kept["role"] = dropped["role"]
    if dropped.get("sex_seen"):
        kept["sex_seen"] = (kept.get("sex_seen") or []) + dropped["sex_seen"]


def finish(cast):
    """Put the settled sex into each look. Returns {ID: reports} for names.json."""
    seen = {}
    for cid, person in cast.items():
        sex, by = settle_sex(person)
        look = described(person)
        seen[cid] = person.pop("sex_seen", [])
        if look:
            person["look"] = look
        if sex:
            person.update(sex=sex, sex_shown_by=by)
    return {cid: rows for cid, rows in seen.items() if rows}


def _length(look):
    words = set(re.findall(r"[a-z]+", re.sub(r"(?:shoulder|chin|medium)[- ]length", "", (look or "").casefold())))
    return {w for w in ("short", "long") if w in words}


def may_be_one(a, b):
    """True when only the guess about sex, not the hair or the body, keeps a and b apart."""
    import series_cast
    (sa, ba), (sb, bb) = settle_sex(a), settle_sex(b)
    if sa and sa == sb or (sa and sb and ba == bb == "body"):
        return False
    la, lb = a.get("look"), b.get("look")
    if not series_cast._traits(la)[0] & series_cast._traits(lb)[0] or series_cast.looks_conflict(la, lb):
        return False
    return not (_length(la) and _length(lb) and not _length(la) & _length(lb))


def suspects(pages, cast):
    """Pairs of IDs to compare by picture, those on the closest pages first."""
    seen, together = screenplay.id_stats(pages)
    order = {str(p.get("page")): k for k, p in enumerate(pages)}
    where = {cid: [order[x] for x in found if x in order] for cid, found in seen.items()}
    ids = sorted((i for i in seen if i in cast and where[i]), key=screenplay.natural_key)
    out = []
    for n, a in enumerate(ids):
        for b in ids[n + 1:]:
            if (min(a, b), max(a, b)) not in together and may_be_one(cast[a], cast[b]):
                out.append((min(abs(x - y) for x in where[a] for y in where[b]), a, b))
    return [(a, b) for _, a, b in sorted(out, key=lambda t: t[0])[:MAX_PAIRS]]


def _overlap(box, others):
    x1, y1, x2, y2 = box
    size = max(1, (x2 - x1) * (y2 - y1))
    return max((max(0, min(x2, o[2]) - max(x1, o[0])) * max(0, min(y2, o[3]) - max(y1, o[1])) / size
                for o in others), default=0)


def figures(cbz, magi, pages, ids):
    """{ID: [whole-figure images, largest first]} from the boxes the reader mapped to an ID. A box
    that shares much of its area with someone else's would show the wrong person, so it is not used."""
    from PIL import Image
    found = {}
    with zipfile.ZipFile(cbz) as zf:
        names = {screenplay.page_label(n): n for n in screenplay.list_pages(zf)}
        for page in pages:
            rec, name = magi.get(str(page.get("page"))), names.get(str(page.get("page")))
            who = {letter: screenplay.base_id(cid) for letter, cid in (page.get("people") or {}).items()}
            if not rec or not name or not set(who.values()) & set(ids):
                continue
            boxes = [screenplay._box(b) for b in rec["detections"].get("characters") or []]
            try:
                im = Image.open(io.BytesIO(zf.read(name))).convert("RGB")
            except (OSError, ValueError):
                continue
            for letter, indexes in screenplay.magi_people(rec).items():
                if who.get(letter) not in ids:
                    continue
                for j in indexes:
                    if j >= len(boxes):
                        continue
                    x1, y1, x2, y2 = box = boxes[j]
                    if min(x2 - x1, y2 - y1) < 0.06 * im.width:
                        continue
                    if _overlap(box, [o for k, o in enumerate(boxes) if k != j]) > MAX_OVERLAP:
                        continue
                    found.setdefault(who[letter], []).append(
                        ((x2 - x1) * (y2 - y1), im.crop((max(0, int(x1)), max(0, int(y1)), int(x2), int(y2)))))
    return {cid: [im for _, im in sorted(rows, key=lambda r: -r[0])[:3]] for cid, rows in found.items()}


def _sheet(images, height=448):
    from PIL import Image
    images = [im.resize((max(1, round(im.width * height / im.height)), height)) for im in images]
    out = Image.new("RGB", (sum(im.width + 12 for im in images), height), "red")
    x = 0
    for im in images:
        out.paste(im, (x, 0))
        x += im.width + 12
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def compare(chat, first, second, prompt=SAME_PROMPT):
    """(same, why): True only when the model says so with the pictures in both orders."""
    sheets, why = [_sheet(first), _sheet(second)], ""
    for pair in (sheets, sheets[::-1]):
        try:
            text = chat([{"role": "user", "content": [{"type": "text", "text": prompt}] + [
                {"type": "image_url", "image_url": {"url": url}} for url in pair]}], 400)[0]
            answer = screenplay.parse_json(text)
        except (OSError, ValueError, KeyError) as e:
            return False, f"not compared: {e!r}"[:120]
        same = isinstance(answer, dict) and answer.get("same") is True
        why = str((answer.get("shares") if same else answer.get("differs")) or "") if isinstance(answer, dict) else ""
        if not same:
            return False, why
    return True, why


def find_same(chat, cbz, magi, pages, cast):
    """({dropped ID: kept ID}, log) of the IDs that are one person."""
    pairs = suspects(pages, cast) if magi else []
    images = figures(cbz, magi, pages, {i for pair in pairs for i in pair}) if pairs else {}
    seen, together = screenplay.id_stats(pages)
    remap, log = {}, []
    for a, b in pairs:
        if a in remap or b in remap or a in remap.values() or b in remap.values():
            continue  # one merge a person: a chain of likenesses is how strangers end up as one
        if not (images.get(a) and images.get(b)):
            log.append({"ids": [a, b], "by": "pictures", "applied": False, "why_not": "no clear picture of both"})
            continue
        same, why = compare(chat, images[a], images[b])
        log.append({"ids": [a, b], "by": "pictures", "reason": why, "applied": same})
        if same:
            keep, drop = sorted((a, b), key=lambda i: -len(seen[i]))
            remap[drop] = keep
            log[-1]["kept"] = keep
    return remap, log
