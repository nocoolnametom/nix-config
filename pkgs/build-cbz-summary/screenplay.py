"""Turn a CBZ into a searchable screenplay with a vision LLM (build-cbz-summary's engine).

Reads pages in order, sends a few at a time to an OpenAI-compatible vision
endpoint, and carries a rolling state between calls: the cast (appearance IDs
C1, C2... with their looks), a story-so-far summary, and the previous window's
last panel. That keeps each request small no matter how long the CBZ is, so a
full volume works the same way a chapter does.

Names are never assigned while reading. Each page reports name evidence (name
cards, self-introductions, who is addressed by name); after the last page a
deterministic weighted vote gives each ID its name (resolve_names), so one
early misreading cannot lock a wrong name in for the rest of the chapter.

Outputs (in --out DIR):
  pages.raw.jsonl  per page, as the model wrote it (IDs, name evidence)
  pages.jsonl      same with resolved names applied (speaker_id kept)
  names.json       evidence rows, vote scores and the final ID -> name map
  screenplay.md    rendered screenplay, with names, ending in a story summary
                   (synopsis, cast, scene-by-scene plot, chapters, keywords)
  summary.json     the same summary as data, plus cast and timing/tokens

The story summary is text-only: a scene-by-scene account written from the named
screenplay (in page-aligned parts for long volumes), then a synopsis, chapter
list and keywords written from that account. --summary-only redoes just this
step for a finished run.

Normally run through build-cbz-summary, which also runs the Magiv3 detector
(magi.py) and reads the server and model from its config. Directly:
  python3 -I screenplay.py BOOK.cbz --out DIR --url URL --model MODEL [--magi MAGI.json]
  API key: env LEMONADE_API_KEY, or --key-file PATH.
"""
import argparse, base64, http.client, io, json, os, re, socket, sys, time, unicodedata, urllib.error, urllib.request, zipfile
from html.parser import HTMLParser
from pathlib import PurePosixPath

from PIL import Image, ImageDraw, ImageFont

import people
import sidecar

IMG_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif"}

SYSTEM = """You transcribe manga/comics into a detailed screenplay for a search index.
Pages are given in reading order. Read panels in the book's reading direction
(right-to-left for manga unless the page is clearly left-to-right).
Be literal and complete: transcribe every text balloon, caption and sound effect
exactly as printed (English). Describe what is visibly happening in each panel,
including setting, who is present, poses, expressions, and actions. Describe all
content plainly and factually, whatever it is; do not skip or soften panels.
CHARACTERS ARE TRACKED BY APPEARANCE, NOT BY NAME. Every distinct person gets
an ID: C1, C2, C3... The cast list you are given says what each ID looks like.
Match each figure to an ID by traits that do NOT change: hairstyle and hair
colour/length, face (eyes, eyebrows, fangs, glasses), build, skin tone, and
fixed accessories (hair clips, ribbons). Clothing is NOT identity: the same
person changes clothes, undresses or wears a costume, and is still the same ID.
Before giving out a new ID, check every existing ID's hair and face; only a
person who matches none of them is new. A new person gets the next free ID and
a cast_updates entry whose "look" lists those lasting traits only (no clothes). In "speaker" and "characters"
write ONLY an ID (or NARRATION / UNKNOWN). NEVER write a name there, even if
you know it: names are worked out later from the evidence you report.
SEX IS NOT GUESSED. Short or spiky hair, an athletic or slim build, a strong face, a
school or work uniform do not show it: many women have short hair, many men have
long hair. Leave it out of "look", and never use it to decide that a figure is
somebody new. Report it (a sex entry) only when the page shows it: by the body
(a bust, a beard) or by words (someone says "he", "her", "sister", "mister" about that
person). A figure with a bust is a woman whatever the hair and clothes. Until it is
known, write "they" or the ID in descriptions.
Name evidence: whenever the page shows which person a name belongs to, add a
name_evidence entry:
  - name_card: a caption, nameplate, or business card naming a visible person
    ("Mori Emi - Idiot", "Editor / Aoi Sato"). Report it even when nobody is
    speaking. "who" is the person the card belongs to if they are shown, else null.
  - introduced: a title, caption, narrator or presenter names a visible person
    ("This is Aoi from the paper!", "We'll end with Reporter Mori's corner!").
    "who" is the person being presented, never the speaker.
  - self_intro: a person says their own name ("I'm Emi", "The name's Hinata").
  - addressed: a speaker calls someone by name ("This is so yummy, Hanako!").
    "who" is the LISTENER being called, never the speaker; also give "speaker".
    A person who says a name is not that person.
  - mentioned: a speaker talks ABOUT someone by name ("the look on Hanako's
    face"); "who" is the person meant if visible, else null; give "speaker".
  - credit: author/artist/publisher names on title pages. These are NOT
    characters; report them only as credit.
Speakers: decide each balloon's speaker from where its tail points (or, for
tailless balloons, which figure it sits beside), not from who is largest in
the panel. A person usually does not answer their own line. If unsure, append
"?" to the ID (e.g. "C2?") rather than guessing silently.
Also transcribe text outside the panels (title, credits, taglines, page
captions) as a panel with setting "page text".
Sound effects: give each one as printed; for Japanese ones add a romanization
and meaning in parentheses, e.g. "ドーン (doon: dramatic reveal)".
Answer in the requested format only, no prose around it."""

PAGE_SCHEMA = """Return JSON of this shape:
{
  "pages": [
    {
      "page": <page label as given>,
      "kind": "story" | "cover" | "chapter_title" | "credits" | "ad" | "blank" | "other",
      "chapter_title": <string or null; set when this page starts a new chapter>,
      "panels": [
        {
          "setting": "<where/when, brief>",
          "characters": ["<ID>", ...],
          "description": "<what is visibly happening, 1-4 sentences; refer to people by ID>",
          "dialogue": [
            {"t": "<T-number if the page is marked, else null>", "speaker": "<ID or UNKNOWN or NARRATION>", "type": "speech"|"thought"|"narration"|"sign"|"whisper"|"shout", "text": "<exact text>"}
          ],
          "sfx": ["<sound effect text>", ...]
        }
      ],
      "people": {"<red letter, if the page is marked>": "<cast ID>"},
      "name_evidence": [
        {"kind": "name_card"|"introduced"|"self_intro"|"addressed"|"mentioned"|"credit", "name": "<name as printed>", "who": "<ID the name belongs to, or null>", "speaker": "<ID who said it, or null>", "quote": "<the text>"}
      ]
    }
  ],
  "cast_updates": [
    {"id": "<ID>", "look": "<lasting traits only: hair, face, build, fixed accessories; no clothes>", "role": "<what they do in the story, brief>",
     "sex": <"female", "male", or null when the page does not show it>, "sex_shown_by": "body"|"words"|null, "sex_why": "<what on the page shows it>"}
  ],
  "story_so_far": "<updated running summary of the whole story to this point, by ID, <= 200 words>"
}"""

COMPACT_SCHEMA = """Answer in this line format (no JSON, no markdown), one line per item:
=PAGE <page label as given> <kind: story|cover|chapter_title|credits|ad|blank|other>
CHAPTER <chapter title>                  (only when this page starts a new chapter)
PEOPLE <letter>=<ID> <letter>=<ID> ...    (required on every page with red letter boxes: every letter)
PANEL <setting, brief> | <ID> <ID> ...
<what is visibly happening, 2-4 full sentences: setting details, who is there, poses, expressions, actions; people by ID>
<T-number or -> <speaker ID|UNKNOWN|NARRATION> <speech|thought|narration|sign|whisper|shout>: <exact text>
<T-number or -> SFX: <sound effect>       (sound effects, even with a T-number: never a dialogue line)
NAME <name_card|introduced|self_intro|addressed|mentioned|credit> <name as printed> who=<ID or -> by=<speaker ID or -> | <the text>
Every text region gets a line, small ones too: labels, captions, lists, intro cards that name a
character. Each text region appears once: never repeat a line. Repeat PANEL blocks for every panel, and =PAGE
blocks for every page. After the last page:
=CAST <ID> | <lasting traits only: hair, face, build, fixed accessories; no clothes> | <role, brief>
   (one line per new person, or when you learn their role)
=SEX <ID> | <female|male> | <body|words> | <what on the page shows it; never hair, build or clothes>
   (whenever these pages show it, for people already in the cast too; omit the line if they do not)
=SERIES <ID> <S-id> | <why the reference image matches; omit the line if it does not>
=STORY <updated running summary of the whole story to this point, by ID, <= 200 words>
Example:
=PAGE 07 story
PEOPLE A=C1 B=C2
PANEL apartment kitchen, morning | C1 C2
C1 grins at the counter and holds up a glass jar of bamboo shoots. Across the table C2 doubles over
coughing, eyes watering, one hand pressed to her mouth.
T1 C1 shout: THIS IS SO YUMMY, HANAKO!
T2 C2? speech: ...huh?
T3 SFX: ゴホッ (goho: cough)
NAME addressed HANAKO who=C2 by=C1 | THIS IS SO YUMMY, HANAKO!"""

DIALOGUE_TYPES = {"speech", "thought", "narration", "sign", "whisper", "shout"}
# The speaker is sometimes left out on labels and captions ("T7 sign: ..."): read those as NARRATION.
_DLINE = re.compile(r"^(T\d+|-)\s+(?:(\S+)\s+)?(\w+)\s*:\s?(.*)$")
_SLINE = re.compile(r"^(?:T\d+|-)\s+(?:\S+\s+)?sfx\s*:\s?(.*)$", re.I)
_NLINE = re.compile(r"^NAME\s+(\w+)\s+(.+?)\s+who=(\S+)\s+by=(\S+)\s*(?:\|\s*(.*))?$")


PAGE_KINDS = ("story", "cover", "chapter_title", "credits", "ad", "blank", "other")

# Exit code when the model server stays unreachable through every retry of a request (a
# restart, a reload, the network): the same "resumable, try later" code as guard.py's
# EXIT_LOW_MEMORY, so cbz-summary-batch keeps the book queued and stops, and the next run
# resumes from the pages already done. Writing those pages as failed instead finished the book
# with holes in it.
EXIT_SERVER_UNREACHABLE = 75


def server_unreachable(what):
    print(f"  the model server did not answer {what} on any try; stopping (exit "
          f"{EXIT_SERVER_UNREACHABLE}, resumable)", file=sys.stderr)
    raise SystemExit(EXIT_SERVER_UNREACHABLE)


# How many more times a page the model left out of its answer is sent again before it is
# recorded as unanswered (a later --resume tries it again).
MISSING_PAGE_RETRIES = 2


def fix_page_labels(pages, labels):
    """Match an answer's pages to the labels of the pages sent; returns the pages kept, in order.
    A label that was not sent (a model may garble a long label) takes the label of the page sent in
    its place. A label given twice is, when a sent page is missing and the answer has no more pages
    than were sent, that missing page; otherwise it is the same page split in two, and the second
    record's panels, names and people are added to the first."""
    pages = [p for p in pages if isinstance(p, dict)]
    used = {str(p.get("page")) for p in pages} & set(labels)
    for i, p in enumerate(pages):
        if str(p.get("page")) not in labels and i < len(labels) and labels[i] not in used:
            p["page"] = labels[i]
            used.add(labels[i])
    out, first = [], {}
    for i, p in enumerate(pages):
        lab = str(p.get("page"))
        if lab in first:
            left = [x for x in labels if x not in used]
            if left and len(pages) <= len(labels):
                p["page"] = labels[i] if i < len(labels) and labels[i] in left else left[0]
                used.add(p["page"])
            else:
                keep = first[lab]
                keep["panels"] = (keep.get("panels") or []) + (p.get("panels") or [])
                keep["name_evidence"] = (keep.get("name_evidence") or []) + (p.get("name_evidence") or [])
                keep["people"] = {**(p.get("people") or {}), **(keep.get("people") or {})}
                continue
        first[str(p.get("page"))] = p
        out.append(p)
    return out


def parse_compact(text):
    """Line format (COMPACT_SCHEMA) -> the same dict the JSON schema gives."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    text = re.sub(r"^```\w*\s*$", "", text, flags=re.M)
    pages, cast, story, series_hints = [], [], "", []
    page = panel = None
    nul = lambda x: None if x in ("-", "", "null", "None") else x
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("=PAGE"):
            # Labels may hold spaces ("[Circle] Title - 001"): the kind is the last word, when it is one.
            label, kind = line[5:].strip(), "story"
            parts = label.rsplit(None, 1)
            if len(parts) == 2 and parts[1].lower() in PAGE_KINDS:
                label, kind = parts[0], parts[1].lower()
            elif label.lower() in PAGE_KINDS:
                label, kind = "", label.lower()
            page = {"page": label or "?", "kind": kind,
                    "chapter_title": None, "panels": [], "people": {}, "name_evidence": []}
            pages.append(page)
            panel = None
        elif line.startswith("=CAST"):
            f = [x.strip() for x in line[5:].split("|")]
            cast.append({"id": f[0], "look": f[1] if len(f) > 1 else "", "role": f[2] if len(f) > 2 else ""})
        elif line.startswith("=SEX"):
            f = [x.strip() for x in line[4:].split("|")]
            if len(f) >= 3:
                cast.append({"id": f[0], "sex": f[1], "sex_shown_by": f[2], "sex_why": " ".join(f[3:])})
        elif line.startswith("=SERIES"):
            body, _, why = line[7:].strip().partition("|")
            bits = body.split()
            if len(bits) >= 2 and base_id(bits[0]) and re.match(r"S\d+$", bits[1], re.I):
                series_hints.append({"id": base_id(bits[0]), "series_id": bits[1].upper(),
                                     "reason": why.strip()})
        elif line.startswith("=STORY"):
            story = line[6:].strip()
        elif page is None:
            continue
        elif line.startswith("CHAPTER "):
            page["chapter_title"] = line[8:].strip()
        elif line.startswith("PEOPLE"):
            for kv in line[6:].split():
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    page["people"][k.strip()] = v.strip()
        elif line.startswith("PANEL"):
            setting, _, who = line[5:].partition("|")
            # "| -" is a panel with nobody in it.
            panel = {"setting": setting.strip(), "characters": [c for c in who.split() if c != "-"], "description": "",
                     "dialogue": [], "sfx": []}
            page["panels"].append(panel)
        elif line.startswith("NAME "):
            m = _NLINE.match(line)
            if m:
                page["name_evidence"].append({"kind": m.group(1), "name": m.group(2).strip(),
                                              "who": nul(m.group(3)), "speaker": nul(m.group(4)),
                                              "quote": (m.group(5) or "").strip()})
        else:
            if panel is None:
                panel = {"setting": "", "characters": [], "description": "", "dialogue": [], "sfx": []}
                page["panels"].append(panel)
            if line.startswith("SFX"):
                panel["sfx"] += [x.strip() for x in line[3:].lstrip(":").split(" / ") if x.strip()]
                continue
            m = _SLINE.match(line)
            if m:
                panel["sfx"].append(m.group(1).strip())
                continue
            m = _DLINE.match(line)
            if m and m.group(3).lower() in DIALOGUE_TYPES:
                panel["dialogue"].append({"t": nul(m.group(1)), "speaker": m.group(2) or "NARRATION",
                                          "type": m.group(3).lower(), "text": m.group(4).strip()})
            else:
                panel["description"] = (panel["description"] + " " + line).strip()
    if not pages:
        raise ValueError("no =PAGE lines in the answer")
    return {"pages": pages, "cast_updates": cast, "story_so_far": story, "series_hints": series_hints}


SUMMARY_SYSTEM = """You write detailed plot summaries of manga from machine-made screenplays.
The screenplay is your only source. Match the source's register and tone: when its wording is
coarse or slangy, use natural comparable language rather than clinical euphemisms.
Keep the account clear and factual, without adding details, exaggerating, or forcing slang.
Use normal capitalization for character names and prose, even when dialogue is in all caps;
do not put "the" before a person's name. Preserve actual acronyms and the wording and
capitalization of direct quotations.
You reply with JSON only, never with advice or questions."""

SCENES_PROMPT = """Screenplay ({part} a manga {unit}, pages {first} to {last}):

{text}
{prior}
TASK: Write a detailed scene-by-scene plot summary of the screenplay above.
- Start a new scene whenever the place, the time or the main action changes. Give each
  scene its page range, as the screenplay's page headings print it.
- For each scene write 3-6 sentences: who is there, what they do and say that matters,
  why, and what it changes. Name concrete places, objects, events and turning points;
  keep the most important lines as short quotes.
- Call each named character by the name the screenplay labels their lines, using normal
  capitalization rather than copying all-caps lettering. A character
  labelled only by an ID such as C3 has no known name: call them by role or look
  ("the bespectacled farm worker"), never by the ID, and keep that description the
  same throughout. Never give one character's actions to another, and add nothing
  the screenplay does not show.
- Skip covers, credits, ads and author notes unless they carry story.
Reply with this JSON only:
{{"scenes": [{{"pages": "<first>-<last>", "setting": "<place, time>", "characters": ["..."], "summary": "..."}}]}}"""

INDEX_PROMPT = """Scene-by-scene plot summary of a manga {unit}:

{scenes}

Cast: {cast}
Chapter headings seen in the pages: {chapters}

TASK: From the summary above, reply with this JSON only:
{{
  "title_guess": "<if evident>",
  "synopsis": "<the whole story in 150-300 words: the setup, the main developments and how it ends; use the summary's names and descriptions, never IDs such as C3, and never give one character's actions to another>",
  "cast": [{{"name": "<each named person in the Cast list, as written there>", "role": "<who they are in the story, 2-8 words, e.g. 'tea saleswoman' or 'her childhood friend'>"}}],
  "chapters": [{{"title": "...", "first_page": "...", "summary": "<2-4 sentences>"}}],
  "themes": ["..."],
  "keywords": ["<searchable terms: places, objects, events, relationships, genre tropes>"]
}}"""

# Screenplay text per scene-summary call; longer screenplays are split on page boundaries.
SUMMARY_CHUNK_CHARS = 90_000


# ---------- page discovery ----------

class _ImgSrc(HTMLParser):
    def __init__(self):
        super().__init__()
        self.srcs = []

    def handle_starttag(self, tag, attrs):
        if tag in ("img", "image"):
            for k, v in attrs:
                if k in ("src", "xlink:href", "href") and v:
                    self.srcs.append(v)


def natural_key(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def list_pages(zf):
    names = [n for n in zf.namelist() if not n.endswith("/")]
    images = [n for n in names if PurePosixPath(n).suffix.lower() in IMG_EXT
              and not PurePosixPath(n).name.startswith(".")]
    htmls = sorted((n for n in names if n.lower().endswith((".html", ".xhtml", ".htm"))), key=natural_key)
    # EPUB-converted CBZs: the HTML files fix the page order.
    if htmls and images:
        order, seen = [], set()
        imgset = set(images)
        for h in htmls:
            p = _ImgSrc()
            p.feed(zf.read(h).decode("utf-8", "replace"))
            for src in p.srcs:
                path = str(PurePosixPath(h).parent / src)
                parts = []
                for seg in path.split("/"):
                    if seg == "..":
                        parts and parts.pop()
                    elif seg not in (".", ""):
                        parts.append(seg)
                path = "/".join(parts)
                if path in imgset and path not in seen:
                    seen.add(path)
                    order.append(path)
        if len(order) >= len(images) * 0.8:
            return order + sorted((i for i in images if i not in seen), key=natural_key)
    return sorted(images, key=natural_key)


def page_label(name):
    """A page's label: its file name without the extension (dots before it are kept: "Vol 1.1 -
    002.png" is "Vol 1.1 - 002", not "Vol 1", which made every page of such a book one page)."""
    return PurePosixPath(name).stem


def encode_page(data, max_edge, quality, magi=None):
    im = Image.open(io.BytesIO(data))
    if magi:
        im = annotate(im.convert("RGB"), magi)
    else:
        im = im.convert("L") if im.mode in ("L", "LA", "1", "P") and _is_gray(im) else im.convert("RGB")
    w, h = im.size
    scale = min(1.0, max_edge / max(w, h))
    if scale < 1.0:
        im = im.resize((round(w * scale), round(h * scale)), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode(), im.size


# ---------- Magi guidance (set-of-mark prompting) ----------

LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def magi_people(rec):
    """Magi's per-page character boxes grouped into people: letter -> [box index]."""
    d = rec["detections"]
    groups = {}
    for j, g in enumerate(d.get("character_cluster_labels") or []):
        groups.setdefault(g, []).append(j)
    # Letter by first appearance so A is the first person in Magi's order.
    order = sorted(groups.values(), key=lambda js: js[0])
    return {LETTERS[k % 26]: js for k, js in enumerate(order)}


def magi_lines(rec):
    """Text regions in Magi's reading order with OCR text and the person each is linked to."""
    d, o = rec["detections"], rec["ocr"]
    letter_of = {j: L for L, js in magi_people(rec).items() for j in js}
    who = {}
    for t, c in d.get("text_character_associations") or []:
        who.setdefault(t, letter_of.get(c))
    essential = d.get("is_essential_text") or []
    out = []
    for i, txt in enumerate(o.get("ocr_texts") or []):
        out.append({"t": f"T{i + 1}", "text": txt.strip(), "person": who.get(i),
                    "essential": bool(essential[i]) if i < len(essential) else True,
                    "box": (o.get("bboxes") or d["texts"])[i]})
    return out


def _box(b):
    """Corners in order: Magi sometimes returns a box with x1 > x2 or y1 > y2."""
    x1, y1, x2, y2 = b
    return min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)


def annotate(im, rec):
    """Draw Magi's people (lettered red boxes) and text regions (blue T-numbers) on the page."""
    d = rec["detections"]
    draw = ImageDraw.Draw(im)
    w, h = im.size
    size = max(14, int(h * 0.022))
    try:
        font = ImageFont.load_default(size=size)
    except TypeError:
        font = ImageFont.load_default()
    lw = max(2, int(h * 0.002))
    for L, js in magi_people(rec).items():
        for j in js:
            x1, y1, x2, y2 = _box(d["characters"][j])
            draw.rectangle([x1, y1, x2, y2], outline=(230, 20, 20), width=lw)
            tx, ty = x1 + lw, y1 + lw
            draw.rectangle([tx, ty, tx + size * 1.2, ty + size * 1.25], fill=(230, 20, 20))
            draw.text((tx + size * 0.2, ty), L, fill=(255, 255, 255), font=font)
    for ln in magi_lines(rec):
        x1, y1, x2, y2 = _box(ln["box"])
        draw.rectangle([x1, y1, x2, y2], outline=(30, 90, 230), width=max(1, lw // 2))
        tag = ln["t"]
        tw = size * 0.62 * len(tag) + 4
        draw.rectangle([x1, y1 - size * 1.15, x1 + tw, y1], fill=(30, 90, 230))
        draw.text((x1 + 2, y1 - size * 1.15), tag, fill=(255, 255, 255), font=font)
    return im


def magi_hint(rec):
    people = magi_people(rec)
    lines = magi_lines(rec)
    out = [f"Detector marks on this page: people {', '.join(people) or 'none'} (red letter boxes; the same "
           "letter on several boxes means the detector thinks it is one person); text regions T1..T"
           f"{len(lines)} (blue tags), in reading order, with the detector's OCR:"]
    # Magi's tail links are left out on purpose: on our test set Qwen was right
    # 66 times to Magi's 21 when they disagreed, and the links pulled Qwen into
    # errors it would not have made (Bamboo). Boxes and text regions help; links don't.
    for ln in lines:
        ess = "" if ln["essential"] else " (probably sound effect/background)"
        out.append(f'  {ln["t"]}{ess}: "{ln["text"]}"')
    return "\n".join(out)


# Example sound-effect words for the detector rules; build-cbz-summary sets it from the
# config's [magi] sound_effects, to name the ones its books use most.
SOUND_EFFECTS = "Whap, Ba-dump, Twitch, Splash, Creak, Thud, Rustle"

MAGI_RULES = """The page images carry marks from a manga detector:
red boxes with letters are people, blue T-numbers are text regions in reading
order, each listed below with the detector's OCR text. Use them as hints:
- Every T-number that is spoken dialogue, a thought, narration or a caption
  becomes a dialogue line carrying its T-number, so nothing is missed.
- SOUND EFFECTS ARE NEVER DIALOGUE, even when they have a T-number: words
  like {sound_effects} go in the panel's sound effects, with no speaker.
  Credits are ignored.
- The OCR text can contain misreadings or invented words: write what the
  image actually shows, not the OCR text.
- Decide every speaker yourself from the balloon tails and the conversation.
- In the people map (the PEOPLE line), give each red letter your cast ID (by hair, face and build).
  Two letters can be the same cast ID; the detector sometimes splits a person.
- The marks are not part of the artwork: do not describe them."""


def _is_gray(im):
    return im.convert("RGB").convert("L").convert("RGB").tobytes() == im.convert("RGB").tobytes()


# ---------- LLM calls ----------

# Called (no arguments) before every request: build-cbz-summary's guard.Gate waits here
# for room on a shared server, or stops the run when memory runs low.
BEFORE_REQUEST = None


class _KeepAliveConnection(http.client.HTTPConnection):
    """A connection the system probes while it waits for a long answer. Without this, a
    request whose connection died with the network waits out the whole --timeout."""

    def connect(self):
        super().connect()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in (("TCP_KEEPIDLE", 60), ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 4)):
            if hasattr(socket, name):
                self.sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)


class _KeepAliveHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_KeepAliveConnection, req)


def chat(args, messages, max_tokens):
    if BEFORE_REQUEST:
        BEFORE_REQUEST()
    body = {
        "model": args.model,
        "messages": messages,
        "temperature": args.temperature,
        "max_tokens": max_tokens,
    }
    if args.json_mode:
        body["response_format"] = {"type": "json_object"}
    if args.thinking:
        body["chat_template_kwargs"] = {"enable_thinking": True, "reasoning_effort": args.thinking}
        body["max_tokens"] = max_tokens + args.thinking_budget
    else:
        # Say so: a model whose server thinks by default would spend max_tokens on thinking
        # and answer nothing (finish_reason=length, empty content).
        body["chat_template_kwargs"] = {"enable_thinking": False}
    req = urllib.request.Request(
        args.url.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {args.key}"},
    )
    t0 = time.time()
    with urllib.request.build_opener(_KeepAliveHandler).open(req, timeout=args.timeout) as r:
        resp = json.load(r)
    dt = time.time() - t0
    choice = resp["choices"][0]
    text = choice["message"].get("content") or ""
    if not text.strip():
        print(f"  empty content (finish_reason={choice.get('finish_reason')}, "
              f"reasoning chars={len(choice['message'].get('reasoning_content') or '')})", file=sys.stderr)
    return text, resp.get("usage", {}), dt


def parse_json(text):
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1)
    start = text.find("{")
    end = text.rfind("}")
    return json.loads(text[start:end + 1])


def window_messages(cast, story, last_panel, batch, compact=False, prior_cast_block="", prior_images=None):
    ctx = []
    if prior_cast_block:
        # Known people from earlier chapters (series_cast.py). Shown on every window so a
        # character who has been absent, and may not be named on these pages, can still be
        # matched to a reference crop.
        ctx.append(prior_cast_block)
    if cast:
        nxt = f"C{max(int(re.sub(r'[^0-9]', '', k) or 0) for k in cast) + 1}"
        ctx.append("Cast so far (match people by these looks; reuse the ID):\n" + "\n".join(
            f"- {cid}: {people.described(c)}" + (f"; role: {c['role']}" if c.get("role") else "")
            for cid, c in sorted(cast.items(), key=lambda kv: natural_key(kv[0])))
            + f"\nA new person gets {nxt}.")
    else:
        ctx.append("Cast so far: nobody yet. The first person you see is C1.")
    if story:
        ctx.append("Story so far: " + story)
    if last_panel:
        ctx.append("Previous panel, for continuity: " + json.dumps(last_panel, ensure_ascii=False))
    labels = ", ".join(str(b["label"]) for b in batch)
    schema = COMPACT_SCHEMA if compact else PAGE_SCHEMA
    if compact and not (prior_cast_block or prior_images):
        schema = "\n".join(line for line in schema.splitlines() if not line.startswith("=SERIES"))
    content = [{"type": "text", "text": "\n\n".join(ctx + [
        f"Transcribe these {len(batch)} page(s), labels in order: {labels}.",
        schema])}]
    if any(b.get("magi") for b in batch):
        content[0]["text"] += "\n\n" + MAGI_RULES.replace("{sound_effects}", SOUND_EFFECTS)
    for img in prior_images or []:
        content.append({"type": "text", "text": img["label"]})
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img['b64']}"}})
    for b in batch:
        txt = f"Page {b['label']}:"
        if b.get("magi"):
            txt += "\n" + magi_hint(b["magi"])
        content.append({"type": "text", "text": txt})
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b['b64']}"}})
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": content}]


# ---------- name resolution ----------

# How much one piece of evidence says "this ID has this name".
WEIGHTS = {"name_card": 5.0, "self_intro": 4.0, "introduced": 3.0, "addressed": 2.0,
           "swapped": 1.0, "mentioned": 0.5}
STRONG_KINDS = ("name_card", "self_intro", "introduced")
# Saying a name (to someone, or about someone) is evidence the SPEAKER is not it.
SPEAKER_PENALTY = 1.5
MIN_SCORE = 1.5
HONORIFICS = r"[-\s]?(?:kun|chan|san|sama|senpai|sensei|nee|nii|neesan|niisan|chi|tan)$"


def base_id(x):
    m = re.match(r"\s*(C\d+)", str(x or ""), re.I)
    return m.group(1).upper() if m else None


# A job title printed in front of a name is not part of the name: "Ultimate Editor Sato".
# A role that is part of the name stays: "Doctor Mori", "Professor X". Courtesy titles stay too.
_JOB_WORDS = {"ULTIMATE", "EDITOR", "CHIEF", "NEWBIE", "VETERAN", "NEWLYWED", "COMIC"}
_COURTESY_WORDS = {"MISS", "MISTER", "MR", "MRS", "MS"}
_TITLE_WORDS = _JOB_WORDS | _COURTESY_WORDS
# Whatever the reader calls these, they do not name anyone.
TITLES = {"SENSEI", "SENPAI", "SEMPAI", "KOHAI", "KOUHAI", "BOSS", "CHIEF", "MASTER", "MISTRESS", "EDITOR", "MANAGER",
          "DIRECTOR", "PRESIDENT", "TEACHER", "PROFESSOR", "DOCTOR", "CAPTAIN", "SIR", "MADAM", "MAAM", "MISS", "MISTER",
          "MR", "MRS", "MS", "SENIOR", "JUNIOR", "ROOKIE", "NEWBIE", "MOM", "MOTHER", "DAD", "FATHER", "BROTHER", "SISTER",
          "HUSBAND", "WIFE", "UNCLE", "AUNT", "AUNTIE", "MOMMY", "MUM", "MUMMY", "MAMA", "DADDY", "PAPA", "SIS", "BRO",
          "GRANDMA", "GRANDPA", "GRANNY", "GRANDMOTHER", "GRANDFATHER"}
_RELATIVES = {"MOM", "MOTHER", "MUM", "MAMA", "DAD", "FATHER", "PAPA", "BROTHER", "SISTER", "HUSBAND", "WIFE", "UNCLE",
              "AUNT", "GRANDMOTHER", "GRANDFATHER", "GRANDMA", "GRANDPA", "SON", "DAUGHTER", "COUSIN", "FRIEND"}
PETS = {"BABE", "BABY", "HONEY", "DARLING", "DEAR", "SWEETIE", "SWEETHEART", "LOVE", "CUTIE", "SUGAR", "BUDDY", "PAL"}


def _drop_through_last_job(words):
    """Drop an employer and job title when a name follows the last job word.

    "Tea Press / Comic Editor Nao" is "Nao". "Comic Editor" alone is left as it is,
    and a name with no job word ("Doctor Mori") is not touched.
    """
    last = -1
    for i, word in enumerate(words):
        if word.upper() in _JOB_WORDS:
            last = i
    if last >= 0 and last < len(words) - 1:
        return words[last + 1:]
    return words


def _plain(text):
    """Without accents: "José" is JOSE, not JOS."""
    return "".join(c for c in unicodedata.normalize("NFKD", str(text or "")) if not unicodedata.combining(c))


def name_key(n):
    # Dots part words: "HANAKO... SAN" is a name and an honorific. A stammer ("H-Hanako")
    # repeats only the first letters.
    n = re.sub(r"\s*(?:\.{2,}|\u2026)\s*", " ", _plain(n))
    n = re.sub(r"\b([A-Za-z]{1,2})-\s*(?=\1[A-Za-z])", "", n, flags=re.I)
    n = re.sub(r"[^A-Za-z' -]", "", str(n or "")).strip().upper()
    n = re.sub(r"\s+", " ", n)
    # Shouted names stretch letters (HANAKO-NEEEE): shorten runs before the honorific check.
    n = re.sub(r"([A-Z])\1{2,}", r"\1\1", n)
    # Possessives and a space left after a broken hyphen (HANAKO- NEE'S).
    n = re.sub(r"-\s+", "-", re.sub(r"'S$", "", n))
    # An honorific is marked off by a hyphen or a space. A bare "Kichi" is a whole name, but
    # an honorific on its own ("Sensei") names nobody.
    n = "" if re.fullmatch(HONORIFICS[len(r"[-\s]?"):-1], n, re.I) else _DISPLAY_HONORIFIC.sub("", n).strip(" -")
    # Lettering breaks long words across lines: AL-PHONSE, COR-NELLO.
    # "Ms Mori" and "Captain Mori" are not one name. A job word with a name after it
    # is not part of the matching name, nor is the employer printed in front of it.
    n = re.sub(r"(?<=[A-Z])-(?=[A-Z])", "", n)
    return " ".join(_drop_through_last_job(n.split()))


# Honorifics only when marked off from the name. A bare "Kichi" or "Monee" is the whole name.
_DISPLAY_HONORIFIC = re.compile(
    r"[-\s](?:kun|chan|san|sama|senpai|sensei|nee|nii|neesan|niisan|chi|tan)$", re.I)


def display_name(n):
    """Name for a reader, still in the source's case. Job words in front are not part of it."""
    text = re.sub(r"[^A-Za-z' -]", "", _plain(n)).strip()
    text = re.sub(r"-\s+", "-", text)
    text = re.sub(r"'s$", "", text, flags=re.I)
    text = _DISPLAY_HONORIFIC.sub("", text).strip(" -")
    text = re.sub(r"\s+", " ", text)
    return " ".join(_drop_through_last_job(text.split()))


def reader_name(n):
    """display_name, then ordinary case. A one-letter name (Professor X) stays a capital."""
    def cap(word):
        if len(word) <= 1 or not (word.isupper() or word.islower()):
            return word
        return word[0].upper() + word[1:].lower()
    return " ".join(cap(word) for word in display_name(n).split())


def _same_word(a, b):
    """Equal, or a nickname/short form: one starts with the other (TOMO/TOMOYA)."""
    if a == b:
        return True
    if a.endswith("'S") or b.endswith("'S"):
        return False  # "Mori's Mom" is not Mori
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 3 and long_.startswith(short)


def cluster_names(names):
    """Group spellings of one person's name -> canonical fullest form.

    A name joins a group only when every word of it matches a word of the group
    ("EMI" and "MORI" join "MORI EMI"; "TOMO" joins "ENDO TOMOYA"), so two
    people who share a surname stay apart ("EDWARD ELRIC", "ALPHONSE ELRIC").
    A name that fits more than one group ("ELRIC") maps to None: ambiguous."""
    names = sorted({n for n in names if n}, key=lambda n: (-len(n.split()), -len(n), n))
    clusters, out = [], {}
    for n in names:
        toks = n.split()
        fits = [c for c in clusters if all(any(_same_word(t, u) for u in c["tokens"]) for t in toks)]
        if len(fits) == 1:
            out[n] = fits[0]["canon"]
        elif fits:
            out[n] = None
        else:
            clusters.append({"canon": n, "tokens": set(toks)})
            out[n] = n
    return out


# A person-name token, not a sentence. "This is Yamada of ..." keeps Yamada;
# "this is about" and "I'm sorry" do not match.
_NAME_WORD = r"[A-Z][A-Za-z']{1,20}"
# "This is Yamada of ..." is an introduction. "This is Suzuki's manuscript" is not.
_INTRO_OTHER = re.compile(
    rf"\bthis is\s+({_NAME_WORD}(?:\s+{_NAME_WORD}){{0,2}})\b(?!\s*'s)(?!-)", re.I)
# The job word ignores case. The name does not: re.I would make [A-Z] match "the".
_CARD = re.compile(
    r"\b(?i:comic\s+)?(?i:editor|author|artist|teacher|doctor|detective|reporter)\s*/\s*"
    rf"({_NAME_WORD}(?:\s+{_NAME_WORD}){{0,2}})\b")
_ROLE_NAME = re.compile(
    r"\b(?i:newbie|veteran|newlywed)?\s*(?i:editor|author|artist)\s+"
    rf"({_NAME_WORD})(?:-?(?i:san|chan|kun|sama|sensei))?\b")
_VOCATIVE = re.compile(rf"\b({_NAME_WORD})-?\s*(?:san|chan|kun|sama|sensei)\b", re.I)
_NOT_A_NAME = {
    "this", "that", "about", "purely", "great", "sorry", "just", "more", "being", "going",
    "gonna", "here", "there", "what", "when", "your", "you", "the", "and", "of", "from",
}


def _panel_ids(pan):
    ids = []
    for raw in (pan.get("characters") or []):
        cid = base_id(raw)
        if cid and cid not in ids:
            ids.append(cid)
    for line in pan.get("dialogue") or []:
        cid = base_id(line.get("speaker"))
        if cid and cid not in ids:
            ids.append(cid)
    return ids


def _only_other(ids, speaker):
    others = [i for i in ids if i != speaker]
    return others[0] if len(others) == 1 else None


def _person_name(text):
    """1-3 name words, or None. Rejects 'about', 'sorry', and a captured clause."""
    words = [w for w in (text or "").replace("-", " ").split() if w]
    if not words or len(words) > 3:
        return None
    if any(w.casefold() in _NOT_A_NAME or len(w) < 2 for w in words):
        return None
    return " ".join(words)


def infer_name_evidence(pages):
    """Add a name card the vision pass left out of a sign it did transcribe.

    Speech is not inferred: 'this is' and an honorific also match ordinary words,
    and those were written onto the cast. A sign that reads
    'Editor / Name' is the only inference. 'who' is set only when that sign's
    panel has one person. Existing evidence rows are kept."""
    pages = json.loads(json.dumps(pages or []))
    for page in pages:
        have = {(e.get("kind"), name_key(e.get("name")), base_id(e.get("who")), base_id(e.get("speaker")))
                for e in page.get("name_evidence") or []}
        for pan in page.get("panels") or []:
            ids = _panel_ids(pan)
            for line in pan.get("dialogue") or []:
                if (line.get("type") or "").lower() != "sign":
                    continue
                text = line.get("text") or ""
                m = _CARD.search(text) or _ROLE_NAME.search(text)
                name = _person_name(m.group(1)) if m else None
                if not name or len(name_key(name) or "") < 3:
                    continue
                who = ids[0] if len(ids) == 1 else None
                speaker = base_id(line.get("speaker_id") or line.get("speaker"))
                key = ("name_card", name_key(name), who, speaker)
                if key in have:
                    continue
                have.add(key)
                page.setdefault("name_evidence", []).append(
                    {"kind": "name_card", "name": name, "who": who, "speaker": speaker,
                     "quote": text, "inferred": True})
    return pages


_NAME_TAG = re.compile(r"\bname\s*-?\s*tag\b|\bnametag\b|\bname\s*-?\s*plate\b|\bnameplate\b", re.I)
_FALSE_TAG = re.compile(
    r"\b(fake|forged|borrowed|stolen|disguise|pretend\w*|wrong name|not (?:her|his|their) name|"
    r"someone else'?s|swapped (?:the )?name)\b", re.I)


def _tag_denied(quote, page):
    """A name tag is not identity when the page says it is false or worn to deceive."""
    if _FALSE_TAG.search(quote or ""):
        return True
    for pan in (page or {}).get("panels") or []:
        text = " ".join([pan.get("description") or ""] + [d.get("text") or "" for d in pan.get("dialogue") or []])
        if _FALSE_TAG.search(text) and _NAME_TAG.search(text + " " + (quote or "")):
            return True
    return False


_FUSED = re.compile(r"(?:SAN|KUN|CHAN|SAMA|SENSEI|SENPAI)$")
_AFTER_NAME = r"(?!\W*(?:san|kun|chan|sama|sensei|senpai|'?s)\b)"


def _said_name(key):
    return r"\W+".join(re.escape(w) for w in key.split())


def introduces(quote, key):
    """True when the line is someone giving their own name: "I'm Mori", "my name is... Mori". Nobody
    adds an honorific to their own name, and "I'm Mori's sister" is someone else."""
    said = _said_name(key) + r"\b" + _AFTER_NAME
    return bool(re.search(
        r"(?<!don't )(?<!never )\b(?:(?:my name(?:'s| is)|call me|such as (?:i|me)|the name's)\b\W*|(?:i'm|i am)\s+)" + said,
        (quote or "").replace("\u2019", "'"), re.I))


def is_title(key):
    """True for a name key that is only a title or a pet name ("MOM", "BIG BRO"): anybody can be called that."""
    words = set(str(key or "").split()) - {"BIG", "LITTLE"}
    return bool(words) and words <= _COURTESY_WORDS | TITLES | PETS


def _owned(row, rows):
    """The person's own name in "Hanako's ...". "Hanako's mother Emi Mori" is Emi Mori. A heading
    ("Hanako Mori's Quiet Day") is Hanako Mori when another line calls that same person Hanako
    (any person, when the reader did not say whose heading it is).
    Anything else ("Hanako's Mom") stays as it is: it tells who someone is, and it is not Hanako."""
    m = re.match(r"(.+?)'S (.+)$", row["name"])
    if not m:
        return row["name"]
    owner, rest = m.group(1), m.group(2).split()
    if rest[0] in _RELATIVES:
        own = " ".join(rest[1:])
        return own if own and len(rest) <= 4 and not is_title(own) else row["name"]
    whose = {row["who"]} if row["who"] else {r["who"] for r in rows} - {None} if row["kind"] == "name_card" else set()
    same = any(r["who"] in whose and set(r["name"].split()) <= set(owner.split()) for r in rows)
    return owner if same else row["name"]


_SPOKEN = {"speech", "thought", "shout", "whisper"}


def _only_spoken(row, pages, at):
    """True when the text of a name card is a line someone says or thinks. The reader sometimes files
    a cry of "Hanako!" as the card of the one who cries it. The line can be on the page before or
    after, because pages are read a few at a time. A card whose text is nowhere stays a card."""
    def flat(text):
        return re.sub(r"[^A-Z0-9]", "", _plain(text).upper())
    name = flat(row.get("name"))
    text = flat(row.get("quote"))
    text = text if name in text else name
    for near in ([at], [at - 1, at + 1]):
        kinds = {(d.get("type") or "").lower() for i in near if 0 <= i < len(pages)
                 for pan in pages[i].get("panels") or [] for d in pan.get("dialogue") or []
                 if text and text in flat(d.get("text"))}
        if kinds:
            return kinds <= _SPOKEN
    return False


def name_rows(pages):
    """(evidence rows with their name keys, words of credited authors and artists)."""
    rows, credits = [], set()
    pages = list(pages or [])
    for at, p in enumerate(pages):
        for e in p.get("name_evidence") or []:
            kind = e.get("kind")
            quote = e.get("quote") or ""
            # A printed name tag is a card, unless this page says the tag is not true.
            if _NAME_TAG.search(quote) and e.get("who") and not _tag_denied(quote, p):
                kind = "name_card"
            key = name_key(e.get("name"))
            if not key:
                continue
            if kind == "credit":
                credits |= {t for t in key.split() if len(t) > 2}
                continue
            if is_title(key):
                continue
            who, by = base_id(e.get("who")), base_id(e.get("speaker"))
            not_card = None
            if e.get("kind") == kind == "name_card" and _only_spoken(e, pages, at):
                # Whose name it is, the line does not say.
                kind, not_card, who = "mentioned", who, None
            if kind in ("addressed", "mentioned") and by and who in (None, by) and introduces(quote, key):
                kind, who = "self_intro", by
            elif kind == "self_intro" and re.search(_said_name(key) + r"\W*(?:san|kun|chan|sama)\b", quote, re.I):
                kind = "mentioned"
            rows.append({"page": p.get("page"), "kind": kind, "name": key, "who": who, "speaker": by,
                         "quote": e.get("quote"), "raw": key, **({"not_card_of": not_card} if not_card else {})})
    # "HANAKOSAN" is Hanako when the line, or another one, has the name apart from the honorific.
    names = {r["name"] for r in rows}
    for r in rows:
        words = [w for w in r["name"].split() if w not in ("MAIDEN", "NAME")] or r["name"].split()
        for i, word in enumerate(words):
            stem = _FUSED.sub("", word)
            if stem != word and len(stem) >= 3 and (stem in names or re.search(
                    re.escape(stem) + r"\W+" + word[len(stem):] + r"\b", r["quote"] or "", re.I)):
                words[i] = stem
        r["name"] = " ".join(words)
    for r, name in [(r, _owned(r, rows)) for r in rows]:
        r["name"] = name
    # A drawn-out "HANAKOO" is the spelling the other lines have.
    count = {}
    for r in rows:
        count[r["name"]] = count.get(r["name"], 0) + 1
    for r in rows:
        flat = re.sub(r"(.)\1", r"\1", r["name"])
        r["name"] = max((n for n in count if re.sub(r"(.)\1", r"\1", n) == flat), key=lambda n: (count[n], -len(n), n))
    return [r for r in rows if not (set(r["name"].split()) & credits)], credits


def _mixed_up(rows, canon):
    """{(ID, name)} that rest on one line only, while other lines call that person something else and
    one of the two names is also given to someone else. The lines about this person are mixed up, so
    one is not enough. A name with a clear owner (three lines, and three times as many) says nothing
    against anyone else: a stray line with it was misread."""
    lines, sure = {}, set()
    for r in rows:
        name = canon.get(r["name"])
        if not name or not r["who"] or r["kind"] == "swapped":
            continue
        if r["kind"] not in STRONG_KINDS and r["who"] == r["speaker"]:
            continue  # they say it, so it is someone else's: the listener was misread
        if r["kind"] in STRONG_KINDS:
            sure.add((r["who"], name))
        lines.setdefault(name, {}).setdefault(r["who"], []).append(r)
    for ids in lines.values():
        most = max(map(len, ids.values()))
        for cid in [c for c, own in ids.items() if most >= 3 and len(own) * 3 <= most]:
            del ids[cid]
    return {(cid, name) for name, by_id in lines.items() for cid, own in by_id.items()
            if len(own) == 1 and (cid, name) not in sure
            and any(other != name and cid in ids and max(len(ids), len(by_id)) > 1 for other, ids in lines.items())}


def resolve_names(pages, spell=None, fits=None):
    """Weighted vote over all name evidence, then a one-to-one assignment.

    Returns (id->name, report). Deterministic, so a wrong name can be traced
    to the evidence rows in names.json.

    cast_volume.py asks again with what the other chapters show: spell maps a misread
    name to the right one, and fits(ID, name) is False for a person who cannot have that
    name (another sex, other hair). A line that names such a person had its two people the wrong
    way round when the one who says it does fit. None is a no that says nothing about who else it is."""
    rows, credits = name_rows(pages)
    for r in rows:
        if spell and r["name"] in spell:
            r["read_as"], r["name"] = r["name"], spell[r["name"]]
        if not fits:
            continue
        by = r["speaker"] if r["speaker"] != r["who"] else None
        if r["who"] and not fits(r["who"], r["name"]):
            if (r["kind"] in ("addressed", "mentioned") and by and fits(r["who"], r["name"]) is False
                    and fits(by, r["name"])):
                r["kind"], r["who"], r["speaker"] = "swapped", by, None
            else:
                r["not_theirs"], r["who"] = r["who"], None
        if r["speaker"] and r["kind"] == "self_intro" and not r["who"]:
            r["kind"], r["speaker"] = "mentioned", None  # the line has the wrong speaker
    canon = cluster_names(r["name"] for r in rows)
    held = _mixed_up(rows, canon)
    score = {}
    for r in rows:
        n = canon[r["name"]]
        if n is None:
            r["dropped"] = "name fits more than one person"
            continue
        if r["kind"] == "self_intro" and r["speaker"] != r["who"]:
            # Nobody introduced themselves: often a credit or blurb ("Juicy debut!! <artist>").
            r["kind"], r["downgraded"] = "mentioned", "self_intro whose speaker is not the person named"
        if r["kind"] in ("addressed", "mentioned") and r["who"] and r["who"] == r["speaker"]:
            r["dropped"] = "speaker and listener are the same ID"
            r["who"] = None
        if r["who"] and r["kind"] in WEIGHTS:
            score[(r["who"], n)] = score.get((r["who"], n), 0) + WEIGHTS[r["kind"]]
        if r["speaker"] and r["kind"] in ("addressed", "mentioned"):
            score[(r["speaker"], n)] = score.get((r["speaker"], n), 0) - SPEAKER_PENALTY
    # A card, introduction, or self-intro names that person. A pile of addressed lines
    # aimed at someone else (the speaker was misread) does not outvote it.
    strong = {}
    for r in rows:
        n = canon.get(r["name"]) if not r.get("dropped") else None
        if n and r.get("who") and r["kind"] in STRONG_KINDS:
            strong.setdefault(n, set()).add(r["who"])
    for (cid, n) in list(score):
        holders = strong.get(n)
        if holders and cid not in holders:
            score[(cid, n)] = 0
    # A printed card locks that ID. Addressed lines, including a name used only inside
    # the story, cannot replace it no matter how often they repeat.
    locked, aliases = {}, {}
    card_score = {}
    for r in rows:
        n = canon.get(r["name"]) if not r.get("dropped") else None
        if n and r.get("who") and r["kind"] == "name_card":
            card_score[(r["who"], n)] = card_score.get((r["who"], n), 0) + WEIGHTS["name_card"]
    for (cid, n), s in sorted(card_score.items(), key=lambda kv: -kv[1]):
        if cid in locked or n in locked.values():
            aliases.setdefault(cid, []).append(n)
            continue
        locked[cid] = n
    assigned, used = dict(locked), set(locked.values())
    for (cid, n), s in sorted(score.items(), key=lambda kv: -kv[1]):
        if cid in locked:
            if n != locked[cid]:
                aliases.setdefault(cid, []).append(n)
            continue
        if s < MIN_SCORE or cid in assigned or n in used or (cid, n) in held or (fits and not fits(cid, n)):
            continue
        assigned[cid] = n
        used.add(n)
    # One name nobody was attached to, and one speaker still unnamed: the name is theirs.
    # A single stray mention is not enough; a name printed more than one way is.
    mentions = {}
    for r in rows:
        n = canon.get(r["name"]) if not r.get("dropped") else None
        if n and n not in used and r["kind"] != "credit":
            mentions[n] = mentions.get(n, 0) + 1
    loose = [n for n, k in mentions.items() if k >= 2]
    speakers = []
    for p in pages:
        for pan in p.get("panels") or []:
            for raw in (pan.get("characters") or []):
                cid = base_id(raw)
                if cid and cid not in speakers:
                    speakers.append(cid)
            for line in pan.get("dialogue") or []:
                cid = base_id(line.get("speaker"))
                if cid and cid not in speakers:
                    speakers.append(cid)
    open_ids = [cid for cid in speakers if cid not in assigned
                and any(base_id(line.get("speaker")) == cid
                        for p in pages for pan in p.get("panels") or [] for line in pan.get("dialogue") or [])]
    # A name that was only mentioned is a review suggestion, never an assignment.
    # Do not suggest it for the person who said it.
    suggestions = []
    if len(loose) == 1:
        said_by = {r["speaker"] for r in rows if not r.get("dropped") and canon.get(r["name"]) == loose[0] and r.get("speaker")}
        candidates = [cid for cid in open_ids if cid not in said_by]
        if len(candidates) == 1:
            suggestions.append({"id": candidates[0], "name": loose[0], "reason": "mentioned, not tied to an ID"})
    addressed = {(r["who"], canon.get(r["name"])) for r in rows
                 if r.get("kind") == "addressed" and not r.get("dropped") and r.get("who")}
    aliases = {cid: [n for n in dict.fromkeys(names)
                     if (cid, n) in addressed and n not in assigned.values() and n not in (locked.get(cid) or "")]
               for cid, names in aliases.items()}
    report = {"assigned": assigned, "locked": locked, "aliases": aliases, "suggestions": suggestions,
              "scores": {f"{c} = {n}": round(s, 2) for (c, n), s in sorted(score.items(), key=lambda kv: -kv[1])},
              "held": [f"{c} = {n}" for c, n in sorted(held)],
              "credits_excluded": sorted(credits), "evidence": rows}
    return assigned, report


_ROLE_WORDS = {"artist", "editor", "teacher", "student", "detective", "doctor", "reporter", "idol"}
_NOT_ROLE_NAME = {"newbie", "veteran", "newlywed", "experienced", "rookie", "famous"}


def align_synopsis(assigned, cast, synopsis):
    """Attach a synopsis name to the one unnamed ID whose role states the same job.

    Suzuki is only mentioned. If the synopsis calls him the veteran artist and exactly
    one unnamed ID's role says artist, that ID gets the name. Zero or several matches
    stay unnamed. A name already locked to someone else is not moved.
    Returns (assigned, notes)."""
    assigned = dict(assigned or {})
    synopsis = synopsis or ""
    used = set(assigned.values())
    notes = []
    # The job word and the name have to be adjacent. A window of 40 characters
    # matched "The" in "The veteran artist".
    for job in _ROLE_WORDS:
        for match in re.finditer(
                rf"\b(?i:{job})\s+([A-Z][A-Za-z'-]{{2,20}})\b",
                synopsis):
            raw = match.group(1)
            key = name_key(raw)
            if (not key or key in used or len(key) < 3 or key.casefold() in _NOT_ROLE_NAME
                    or key.casefold() in _NOT_A_NAME):
                continue
            holders = [cid for cid, person in (cast or {}).items()
                       if cid not in assigned and job in (person.get("role") or "").casefold()]
            if len(holders) != 1:
                notes.append({"name": key, "role": job, "ids": holders, "applied": False})
                continue
            assigned[holders[0]] = key
            used.add(key)
            notes.append({"name": key, "role": job, "ids": holders, "applied": True})
    return assigned, notes


def _close_spelling(a, b):
    """One letter off, including a doubled letter (MILLI/MILLY). Not a nickname."""
    if not a or not b or a == b:
        return a == b and bool(a)
    if re.sub(r"(.)\1", r"\1", a) == re.sub(r"(.)\1", r"\1", b):
        return True
    # Short names one letter apart are different names: Mio and Rio.
    if min(len(a), len(b)) < 5:
        return False
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) <= 1
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    i = j = skipped = 0
    while i < len(short) and j < len(long_):
        if short[i] == long_[j]:
            i += 1
        else:
            skipped += 1
            if skipped > 1:
                return False
        j += 1
    return True


def review_ids(pages, assigned):
    """{id: reason} for a link that must wait for review.

    One stray line does not block. A title, an empty key and a near-identical
    spelling are not a second name. A nickname, a full name against a surname,
    and someone saying their own name are allowed.
    """
    addressed, third, positive = {}, {}, {}
    for page in pages or []:
        for evidence in page.get("name_evidence") or []:
            who = base_id(evidence.get("who"))
            speaker = base_id(evidence.get("speaker"))
            key = name_key(evidence.get("name"))
            if not key or key in _JOB_WORDS or key in _COURTESY_WORDS or len(key) < 3:
                continue
            if evidence.get("kind") == "addressed" and who:
                addressed.setdefault(who, []).append(key)
            own = name_key((assigned or {}).get(who))
            if (who and own and evidence.get("kind") in ("addressed", "introduced", "name_card", "self_intro")
                    and _close_spelling(key, own)):
                positive[who] = positive.get(who, 0) + 1
            # Exact key only. A near spelling is a different name, not this person talking about themself.
            if (evidence.get("kind") == "mentioned" and speaker and key == name_key((assigned or {}).get(speaker))
                    and not re.search(r"\b(?:i'm|i am|my name)\b", evidence.get("quote") or "", re.I)):
                third[speaker] = third.get(speaker, 0) + 1
    blocked = {}
    for cid, keys in addressed.items():
        groups = []
        for key in keys:
            for group in groups:
                if _close_spelling(key, group[0]) or _close_spelling(key.split()[0], group[0].split()[0]):
                    group.append(key)
                    break
            else:
                groups.append([key])
        assigned_key = name_key((assigned or {}).get(cid))
        own_groups, other_groups = [], []
        for group in groups:
            if len(group) < 2:
                continue
            matches_assigned = assigned_key and any(
                _close_spelling(key, assigned_key) or _close_spelling(key.split()[0], assigned_key.split()[0])
                for key in group)
            (own_groups if matches_assigned else other_groups).append(group)
        # One repeated name is not a conflict. A few misread lines do not outweigh the assigned name.
        if len(other_groups) + len(own_groups) < 2:
            continue
        other_n = sum(len(group) for group in other_groups)
        own_n = sum(len(group) for group in own_groups)
        if other_n >= 2 and other_n * 2 >= max(own_n, positive.get(cid, 0), 1):
            blocked[cid] = "addressed by two names, more than once each"
    for speaker, count in third.items():
        # A misread speaker looks the same, so this must outweigh the lines that do name them.
        if count >= 2 and count > positive.get(speaker, 0):
            blocked[speaker] = "refers to their own name in the third person, more than once"
    return blocked


def label_for(x, assigned, cast):
    """C2 -> EMI if resolved, else 'C2 (short dark hair, ...)'. Keeps a trailing '?'."""
    s = str(x or "")
    cid = base_id(s)
    if not cid:
        return s
    unsure = "?" if "?" in s else ""
    if cid in assigned:
        # The full form. display_names is what readers see; stripping here hides it from that pass.
        return assigned[cid] + unsure
    look = (cast.get(cid) or {}).get("look", "")
    return f"{cid}{unsure} ({look[:60]})" if look else cid + unsure


def apply_names(pages, assigned, cast):
    out = []
    for p in pages:
        p = json.loads(json.dumps(p))
        for pan in p.get("panels") or []:
            pan["character_ids"] = [base_id(c) for c in pan.get("characters") or []]
            pan["characters"] = [label_for(c, assigned, cast) for c in pan.get("characters") or []]
            for d in pan.get("dialogue") or []:
                d["speaker_id"] = base_id(d.get("speaker")) or d.get("speaker")
                d["speaker"] = label_for(d.get("speaker"), assigned, cast)
            if pan.get("description"):
                pan["description"] = re.sub(
                    r"\bC\d+\b", lambda m: assigned[m.group(0)] if m.group(0) in assigned else m.group(0),
                    pan["description"])
        out.append(p)
    return out


def display_names(pages, cast):
    """Set the reader-facing name once: cast, speakers, panel characters and descriptions.

    Job words come off and the case is fixed here. Transcribed dialogue and name evidence
    stay verbatim. The caller keeps the full form in raw_cast for matching.
    """
    pages = json.loads(json.dumps(pages))
    cast = json.loads(json.dumps(cast))
    names = {}
    for person in cast.values():
        name = person.get("name")
        if not name:
            continue
        shown = reader_name(name)
        person["name"] = shown
        for form in (name, name.upper(), display_name(name), display_name(name).upper(), shown):
            if form and len(form) > 1:
                names[form] = shown
    pattern = (re.compile(r"(?<!\w)(?:" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
                          + r")(?!\w)") if names else None)

    def replace(text):
        return pattern.sub(lambda m: names[m.group(0)], text) if pattern and isinstance(text, str) else text

    for person in cast.values():
        for field in ("look", "role"):
            if field in person:
                person[field] = replace(person[field])
    for page in pages:
        for panel in page.get("panels") or []:
            panel["characters"] = [replace(c) for c in panel.get("characters") or []]
            if "description" in panel:
                panel["description"] = replace(panel["description"])
            for line in panel.get("dialogue") or []:
                if "speaker" in line:
                    line["speaker"] = replace(line["speaker"])
    return pages, cast


# ---------- merging split IDs ----------

MERGE_PROMPT = """These are the people an earlier pass tracked through one manga chapter,
each by an appearance ID. Sometimes the same person was given two IDs, usually
after a change of clothes, undressing, or a different camera angle.

Cast (lasting traits, role, pages seen):
{cast}

Pairs that never appear in the same panel (only these may be merged):
{pairs}

Which of these pairs are the SAME person? Judge by hairstyle, hair colour, face,
build and role in the story, not clothing. A sex given for only one of them is not a difference. Merge only when you are confident;
different people who look alike must stay apart.
Answer JSON only: {{"merges": [{{"ids": ["<ID>", "<ID>"], "reason": "<why>"}}]}}"""


def id_stats(pages):
    seen, together = {}, set()
    for p in pages:
        for pan in p.get("panels") or []:
            ids = {base_id(c) for c in pan.get("characters") or []}
            ids |= {base_id(d.get("speaker")) for d in pan.get("dialogue") or []}
            ids.discard(None)
            for i in ids:
                seen.setdefault(i, set()).add(str(p.get("page")))
            for a in ids:
                for b in ids:
                    if a < b:
                        together.add((a, b))
    return seen, together


def find_merges(args, pages, cast):
    """Ask the model which never-together IDs are one person; enforce the rules in code."""
    seen, together = id_stats(pages)
    ids = sorted(seen, key=natural_key)
    pairs = [(a, b) for i, a in enumerate(ids) for b in ids[i + 1:] if (min(a, b), max(a, b)) not in together]
    if not pairs:
        return {}, []
    def pg(i):
        ps = sorted(seen[i], key=natural_key)
        return f"{len(ps)} pages ({ps[0]}..{ps[-1]})"
    cast_txt = "\n".join(f"- {i}: {people.described(cast.get(i) or {}) or '?'}; role: {(cast.get(i) or {}).get('role', '?')}; {pg(i)}"
                         for i in ids)
    pair_txt = ", ".join(f"{a}+{b}" for a, b in pairs)
    try:
        out, _, _ = chat(args, [{"role": "user", "content": MERGE_PROMPT.format(cast=cast_txt, pairs=pair_txt)}], 1500)
        proposed = parse_json(out).get("merges") or []
    except Exception as e:
        print(f"  merge pass failed: {e!r}", file=sys.stderr)
        return {}, []
    allowed = {frozenset(x) for x in pairs}
    parent = {i: i for i in ids}
    def root(i):
        while parent[i] != i:
            i = parent[i]
        return i
    log = []
    for m in proposed:
        pair = [base_id(x) for x in (m.get("ids") or [])][:2]
        if len(pair) != 2 or None in pair or frozenset(pair) not in allowed:
            log.append({"ids": m.get("ids"), "reason": m.get("reason"), "applied": False, "why_not": "not an allowed pair"})
            continue
        ra, rb = root(pair[0]), root(pair[1])
        # A merged group must still never share a panel.
        ga = {i for i in ids if root(i) == ra}
        gb = {i for i in ids if root(i) == rb}
        if any((min(x, y), max(x, y)) in together for x in ga for y in gb):
            log.append({"ids": pair, "reason": m.get("reason"), "applied": False, "why_not": "groups share a panel"})
            continue
        # Keep the ID seen on more pages.
        keep, drop = sorted((ra, rb), key=lambda i: -len(seen[i]))
        parent[drop] = keep
        log.append({"ids": pair, "reason": m.get("reason"), "applied": True, "kept": keep})
    remap = {i: root(i) for i in ids if root(i) != i}
    return remap, log


def apply_merges(pages, remap):
    if not remap:
        return pages
    def fix(x):
        cid = base_id(x)
        if not cid or cid not in remap:
            return x
        return re.sub(r"C\d+", remap[cid], str(x), count=1, flags=re.I)
    out = []
    for p in pages:
        p = json.loads(json.dumps(p))
        for pan in p.get("panels") or []:
            chars = []
            for c in pan.get("characters") or []:
                c = fix(c)
                if c not in chars:
                    chars.append(c)
            pan["characters"] = chars
            for d in pan.get("dialogue") or []:
                d["speaker"] = fix(d.get("speaker"))
            if pan.get("description"):
                pan["description"] = re.sub(r"\bC\d+\b", lambda m: remap.get(m.group(0), m.group(0)), pan["description"])
        for e in p.get("name_evidence") or []:
            e["who"], e["speaker"] = fix(e.get("who")), fix(e.get("speaker"))
        if p.get("people"):
            p["people"] = {letter: fix(cid) for letter, cid in p["people"].items()}
        out.append(p)
    return out


# ---------- rendering ----------

def render(pages):
    out = []
    for p in pages:
        if p.get("chapter_title"):
            out.append(f"\n## {p['chapter_title']}\n")
        out.append(f"\n### Page {p.get('page')}  [{p.get('kind', 'story')}]\n")
        for i, pan in enumerate(p.get("panels") or [], 1):
            who = ", ".join(pan.get("characters") or [])
            out.append(f"**Panel {i}.** _{pan.get('setting', '')}_" + (f" — {who}" if who else ""))
            if pan.get("description"):
                out.append(pan["description"])
            for d in pan.get("dialogue") or []:
                t = d.get("type", "speech")
                tag = "" if t == "speech" else f" ({t})"
                out.append(f"> **{d.get('speaker', 'UNKNOWN')}**{tag}: {d.get('text', '')}")
            if pan.get("sfx"):
                out.append("SFX: " + " / ".join(pan["sfx"]))
            out.append("")
    return "\n".join(out)


# ---------- story summary (text-only passes over the named screenplay) ----------

def _json_call(args, prompt, max_tokens, what):
    unreachable = 0
    for attempt in range(3):
        try:
            out, usage, dt = chat(args, [{"role": "system", "content": SUMMARY_SYSTEM},
                                          {"role": "user", "content": prompt}], max_tokens)
            return parse_json(out), dt
        except (ValueError, KeyError) as e:
            print(f"  bad JSON in {what} (try {attempt + 1}): {e}", file=sys.stderr)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            print(f"  {what} request failed (try {attempt + 1}): {e!r}", file=sys.stderr)
            unreachable += 1
            time.sleep(60 * (attempt + 1))
    if unreachable == 3:
        server_unreachable(what)
    raise RuntimeError(f"{what} failed")


ID_RE = re.compile(r"\bC\d+\b")

REWRITE_PROMPT = """Text from a manga plot summary:

{text}

It calls some people by IDs ({ids}), which mean nothing to a reader. What each one looks like or does:
{who}

TASK: Return the same text with every ID replaced by a short description of that person, such as
"the waitress" or "the customer", using the same description each time. Change nothing else.
Reply with this JSON only: {{"text": "..."}}"""


def scrub_ids(text, cast_named, call):
    """Replace leftover appearance IDs in reader-facing text with descriptions (one model call).

    The prompts already forbid IDs, but the model sometimes keeps them for unnamed people.
    A rewrite that is empty or still has IDs is not used; the text is kept with a warning.
    Returns (text, seconds).
    """
    ids = sorted(set(ID_RE.findall(text or "")), key=lambda i: int(i[1:]))
    if not ids:
        return text, 0.0
    who = "\n".join(f"{i}: " + ("; ".join(b for b in ((cast_named.get(i) or {}).get(k) for k in ("role", "look")) if b)
                                 or "no description") for i in ids)
    data, dt = call(REWRITE_PROMPT.format(text=text, ids=", ".join(ids), who=who), 2000, "ID rewrite")
    new = data.get("text") if isinstance(data, dict) else None
    if isinstance(new, str) and new.strip() and not ID_RE.search(new):
        return new.strip(), dt
    print(f"  warning: IDs {', '.join(ids)} left in the summary text", file=sys.stderr)
    return text, dt


def name_ids(text, cast_named):
    """Replace appearance IDs (C1, C2...) in free text with resolved names."""
    return re.sub(r"\bC\d+\b", lambda m: display_name((cast_named.get(m.group(0)) or {}).get("name"))
                  or m.group(0), text or "")


def named_cast(cast_named):
    return {cid: dict(c, look=name_ids(c.get("look"), cast_named), role=name_ids(c.get("role"), cast_named))
            for cid, c in cast_named.items()}


def cast_line(cast_named):
    rows = []
    for cid, c in cast_named.items():
        label = display_name(c.get("name")) or f"unnamed {cid}"
        bits = [b for b in (c.get("look"), c.get("role")) if b]
        rows.append(f"{label} ({'; '.join(bits)})" if bits else label)
    return "; ".join(rows) or "unknown"


def summary_name_case(text, cast):
    """Fix all-caps resolved names in generated prose, leaving quoted dialogue verbatim."""
    names = {c["name"].upper(): c["name"] for c in cast.values() if c.get("name")}
    if not names or not isinstance(text, str):
        return text
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
                         + r")(?!\w)")
    parts = re.split(r'("[^"]*"|“[^”]*”)', text)
    return "".join(part if i % 2 else pattern.sub(lambda m: names[m.group(0)], part)
                   for i, part in enumerate(parts))


def summarize(args, named, cast_named):
    """Scene-by-scene plot account, then synopsis/chapters/keywords from that account.

    Long screenplays go in page-aligned chunks; each chunk sees the last scenes
    before it, so a volume is summarized the same way a chapter is.
    """
    unit = "volume" if len(named) > 60 else "chapter"
    chunks, cur, size = [], [], 0
    for p in named:
        t = render([p])
        if cur and size + len(t) > SUMMARY_CHUNK_CHARS:
            chunks.append(cur)
            cur, size = [], 0
        cur.append((p, t))
        size += len(t)
    if cur:
        chunks.append(cur)
    scenes, seconds = [], 0.0
    for k, ch in enumerate(chunks):
        prior = ""
        if scenes:
            recent = " ".join(f"[pp. {s.get('pages')}] {s.get('summary', '')}" for s in scenes[-4:])
            prior = f"\nWhat happened just before these pages: {recent}\n"
        part = "all of" if len(chunks) == 1 else f"part {k + 1} of {len(chunks)} of"
        prompt = SCENES_PROMPT.format(part=part, unit=unit, first=ch[0][0].get("page"), last=ch[-1][0].get("page"),
                                      prior=prior, text="".join(t for _, t in ch))
        data, dt = _json_call(args, prompt, 8000, f"scene summary {k + 1}/{len(chunks)}")
        for scene in data.get("scenes") or []:
            if isinstance(scene, dict) and scene.get("summary"):
                scene["summary"] = summary_name_case(scene["summary"], cast_named)
                if isinstance(scene.get("characters"), list):
                    scene["characters"] = [summary_name_case(c, cast_named) for c in scene["characters"]]
                scenes.append(scene)
        seconds += dt
    heads = [f"{p.get('chapter_title')} (page {p.get('page')})" for p in named if p.get("chapter_title")]
    account = "\n".join(f"[pages {s.get('pages')}] {s.get('setting', '')}: {s['summary']}" for s in scenes)
    index, dt = _json_call(args, INDEX_PROMPT.format(unit=unit, cast=cast_line(cast_named),
                                                     chapters="; ".join(heads) or "none", scenes=account),
                           4000, "index")
    # Synopsis and chapter summaries are shown to readers (ComicInfo): no IDs there.
    def call(prompt, max_tokens, what):
        return _json_call(args, prompt, max_tokens, what)
    index["synopsis"], extra = scrub_ids(index.get("synopsis"), cast_named, call)
    index["synopsis"] = summary_name_case(index["synopsis"], cast_named)
    dt += extra
    for person in index.get("cast") or []:
        if isinstance(person, dict):
            for key in ("name", "role"):
                if key in person:
                    person[key] = summary_name_case(person[key], cast_named)
    for ch in index.get("chapters") or []:
        if isinstance(ch, dict) and ch.get("summary"):
            ch["summary"], extra = scrub_ids(ch["summary"], cast_named, call)
            ch["summary"] = summary_name_case(ch["summary"], cast_named)
            dt += extra
    index["scenes"] = scenes
    return index, round(seconds + dt, 1)


MIN_CAST_LINES = 3  # unnamed characters with fewer lines are only counted in the cast list


def line_counts(named):
    n = {}
    for p in named:
        for pan in p.get("panels") or []:
            for d in pan.get("dialogue") or []:
                cid = base_id(d.get("speaker_id") or "")
                if cid:
                    n[cid] = n.get(cid, 0) + 1
    return n


def called_line(person, cast):
    """The other names a chapter uses for this person (cast_links.py), and who uses them."""
    have, out = set(name_key(person.get("name")).split()), []
    for row in person.get("called") or []:
        if set(row["name"].split()) <= have:
            continue
        by = [display_name((cast.get(cid) or {}).get("name")) or cid for cid in row.get("by") or []]
        kind = {"pet": "pet name", "family": "family name", "given": "given name", "full": "full name"}
        out.append(f"{reader_name(row['name'])} ({kind.get(row['kind'], row['kind'])}"
                   + (f", by {' and '.join(by)}" if by else "") + ")")
    return "; ".join(out)


def render_summary(index, cast_named, lines=None):
    lines = lines or {}
    out = ["\n---\n", "## Story summary\n"]
    if index.get("synopsis"):
        out += ["### Synopsis\n", index["synopsis"], ""]
    if cast_named:
        out.append("### Cast\n")
        keep = [cid for cid, c in cast_named.items() if c.get("name") or lines.get(cid, 0) >= MIN_CAST_LINES]
        keep.sort(key=lambda cid: (not cast_named[cid].get("name"), -lines.get(cid, 0)))
        for cid in keep:
            c = cast_named[cid]
            bits = "; ".join(b for b in (c.get("role"), c.get("look")) if b)
            label = display_name(c.get("name")) or f"Unnamed ({cid})"
            if c.get("series_id"):
                label += f" [{c['series_id']}]"
            out.append(f"- **{label}**" + (f" — {bits}" if bits else ""))
            other = called_line(c, cast_named)
            if other:
                out.append(f"  - also called: {other}")
        rest = len(cast_named) - len(keep)
        if rest:
            out.append(f"- _and {rest} minor or unnamed characters with fewer than {MIN_CAST_LINES} lines_")
        out.append("")
    if index.get("scenes"):
        out.append("### Plot, scene by scene\n")
        for s in index["scenes"]:
            where = f" · _{s['setting']}_" if s.get("setting") else ""
            out += [f"**Pages {s.get('pages', '?')}**{where}  ", s["summary"], ""]
    chapters = index.get("chapters") or []
    if len(chapters) > 1:
        out.append("### Chapters\n")
        for c in chapters:
            out.append(f"- **{c.get('title', '?')}** (from page {c.get('first_page', '?')}): {c.get('summary', '')}")
        out.append("")
    if index.get("themes"):
        out += ["**Themes:** " + ", ".join(index["themes"]), ""]
    if index.get("keywords"):
        out += ["**Keywords:** " + ", ".join(index["keywords"]), ""]
    return "\n".join(out)


def markdown(named, summary):
    """screenplay.md of a finished run (the pages, then the story summary), as write_summary makes it."""
    md = render(named)
    if summary.get("index") and not summary.get("index_error"):
        md += "\n" + render_summary(summary["index"], named_cast(summary.get("cast") or {}), line_counts(named))
    return md


def write_summary(args, named, cast_named, summary):
    """Add the story summary to summary.json and to the end of screenplay.md."""
    cast_named = named_cast(cast_named)
    md = render(named)
    if not args.no_synopsis:
        try:
            summary["index"], summary["synopsis_seconds"] = summarize(args, named, cast_named)
            summary.pop("index_error", None)
            md += "\n" + render_summary(summary["index"], cast_named, line_counts(named))
        except Exception as e:  # keep the per-page work even if this fails
            summary["index_error"] = repr(e)
            print(f"summary failed: {e!r}", file=sys.stderr)
    open(os.path.join(args.out, "screenplay.md"), "w").write(md)
    json.dump(summary, open(os.path.join(args.out, "summary.json"), "w"), indent=2, ensure_ascii=False)


# ---------- main ----------

def main(argv=None):
    ap = argparse.ArgumentParser(prog="screenplay.py")
    ap.add_argument("cbz")
    ap.add_argument("--out", required=True)
    ap.add_argument("--url", default=os.environ.get("LEMONADE_URL", "http://127.0.0.1:13305/api/v1"))
    ap.add_argument("--model", required=True, help="vision model, as the server's /models lists it")
    ap.add_argument("--key-file")
    ap.add_argument("--pages-per-call", type=int, default=2)
    ap.add_argument("--max-edge", type=int, default=1600, help="longest side in px sent to the model")
    ap.add_argument("--quality", type=int, default=85)
    ap.add_argument("--limit", type=int, help="only the first N pages (for quick tests)")
    ap.add_argument("--max-tokens", type=int, default=6000)
    ap.add_argument("--temperature", type=float, default=0.2)
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--json-mode", action="store_true", help="send response_format json_object")
    ap.add_argument("--format", choices=["json", "compact"], default="compact",
                    help="answer format asked of the model per window: compact is a line format, fewer tokens")
    ap.add_argument("--no-synopsis", action="store_true", help="skip the story summary at the end")
    ap.add_argument("--summary-only", action="store_true",
                    help="redo only the story summary of a finished run in --out (no page reading)")
    ap.add_argument("--magi", help="Magiv3 output JSON (magi.py) for this CBZ: marks people/text on the pages")
    ap.add_argument("--save-marked", action="store_true", help="also write the marked page images to OUT/marked/")
    ap.add_argument("--save-raw", action="store_true", help="also write each model answer to OUT/raw/")
    ap.add_argument("--no-merge", action="store_true", help="skip the pass that merges split character IDs")
    ap.add_argument("--resume", action="store_true", help="keep pages already in OUT/pages.jsonl and continue")
    ap.add_argument("--thinking", choices=["low", "high", "xhigh"], help="turn on Qwen4 thinking at this effort")
    ap.add_argument("--thinking-budget", type=int, default=16000, help="extra max_tokens allowed for thinking")
    ap.add_argument("--prior-cast", help="series-cast JSON (series_cast.py): known people/plot from earlier chapters")
    ap.add_argument("--show-prior-cast", action="store_true",
                    help="also show the model those people while it reads (experimental: it copies them onto strangers)")
    args = ap.parse_args(argv)
    args.key = (open(args.key_file).read().strip() if args.key_file
                else os.environ.get("LEMONADE_API_KEY", ""))
    if args.summary_only:
        return summary_only(args)
    os.makedirs(args.out, exist_ok=True)

    prior_block, prior_doc, prior_images, series_name, author = "", None, [], "", ""
    # The earlier cast is matched after the read and never shown to the model: when it was, the
    # model gave new people an earlier person's looks, and strangers were linked.
    if args.prior_cast:
        import series_cast
        prior_doc = series_cast.load(args.prior_cast)
        if not prior_doc:
            raise SystemExit(f"prior cast not readable or wrong format: {args.prior_cast}")
        prior_doc = series_cast.without_source(prior_doc, os.path.basename(args.cbz))
        if args.show_prior_cast:
            prior_images = series_cast.reference_images(prior_doc, os.path.dirname(args.prior_cast))
        import comicinfo
        fields = comicinfo.current(comicinfo.read(args.cbz))
        carry_plot = series_cast.is_manga(fields)
        _, series_name = series_cast.folder_key(args.cbz)
        author = series_cast.author_key(fields)
        if args.show_prior_cast:
            prior_block = series_cast.prior_prompt_block(
                prior_doc, with_images=bool(prior_images), series_name=series_name, carry_plot=carry_plot)
        print(f"prior cast: {len(prior_doc.get('characters') or [])} people, "
              f"{len(prior_images)} reference crops from {args.prior_cast}", file=sys.stderr)

    magi = {str(r["page"]): r for r in sidecar.magi_pages(json.load(open(args.magi)))} if args.magi else {}
    zf = zipfile.ZipFile(args.cbz)
    names = list_pages(zf)
    if args.limit:
        names = names[: args.limit]
    print(f"{len(names)} pages", file=sys.stderr)

    cast, story, last_panel, series_hints = {}, "", None, {}
    pages, stats = [], []
    # Raw pages use appearance IDs (C1, C2...); names are resolved after the last page.
    jpath = os.path.join(args.out, "pages.raw.jsonl")
    spath = os.path.join(args.out, "state.json")
    done = set()
    labels = {page_label(n) for n in names}
    if args.resume and os.path.exists(jpath):
        for line in open(jpath):
            p = json.loads(line)
            # Skip failed pages, and pages whose label is none of this book's (from an older version).
            if p.get("error") or str(p.get("page")) not in labels:
                continue
            pages.append(p)
            done.add(str(p.get("page")))
            if p.get("panels"):
                last_panel = p["panels"][-1]
        if os.path.exists(spath):
            st = json.load(open(spath))
            cast, story, stats = st.get("cast", {}), st.get("story", ""), st.get("stats", [])
        print(f"resuming: {len(done)} pages already done", file=sys.stderr)
    jl = open(jpath, "w")
    for p in pages:
        jl.write(json.dumps(p, ensure_ascii=False) + "\n")
    queue = [n for n in names if page_label(n) not in done]
    missed = {}
    while queue:
        chunk, queue = queue[: args.pages_per_call], queue[args.pages_per_call:]
        batch = []
        for n in chunk:
            mrec = magi.get(page_label(n))
            b64, size = encode_page(zf.read(n), args.max_edge, args.quality, mrec)
            batch.append({"name": n, "label": page_label(n), "b64": b64, "size": size, "magi": mrec})
            if args.save_marked and mrec:
                os.makedirs(os.path.join(args.out, "marked"), exist_ok=True)
                open(os.path.join(args.out, "marked", f"{page_label(n)}.jpg"), "wb").write(base64.b64decode(b64))
        msgs = window_messages(cast, story, last_panel, batch, compact=args.format == "compact",
                               prior_cast_block=prior_block, prior_images=prior_images)
        unreachable = 0
        for attempt in range(4):
            text = ""
            try:
                text, usage, dt = chat(args, msgs, args.max_tokens)
                if args.save_raw:
                    os.makedirs(os.path.join(args.out, "raw"), exist_ok=True)
                    open(os.path.join(args.out, "raw", f"{batch[0]['label']}.txt"), "w").write(text)
                data = parse_compact(text) if args.format == "compact" else parse_json(text)
                break
            except (ValueError, KeyError) as e:
                print(f"  bad JSON on pages {[b['label'] for b in batch]} (try {attempt + 1}): {e}", file=sys.stderr)
                open(os.path.join(args.out, f"raw-{batch[0]['label']}-{attempt}.txt"), "w").write(text)
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                wait = 60 * (attempt + 1)
                print(f"  request failed on pages {[b['label'] for b in batch]} (try {attempt + 1}): {e!r}; retrying in {wait}s", file=sys.stderr)
                unreachable += 1
                time.sleep(wait)
        else:
            if unreachable == 4:
                server_unreachable(f"for pages {[b['label'] for b in batch]}")
            # Bad answers every time: record the pages as failed and go on (a later --resume
            # sends them again).
            data = {"pages": [{"page": b["label"], "kind": "other", "panels": [], "error": "unparsed"} for b in batch]}
            usage, dt = {}, 0
        for hint in data.get("series_hints") or []:
            cid = base_id(hint.get("id"))
            sid = str(hint.get("series_id") or "")
            if cid and re.match(r"S\d+$", sid, re.I):
                series_hints[cid] = sid.upper()
        for r in data.get("cast_updates") or []:
            cid = base_id(r.get("id"))
            if cid:
                # First description of a look wins: later batches may not redefine an ID.
                c = cast.setdefault(cid, {})
                # What it says about the body, and each report of a sex, is weighed at the end.
                people.note_look(c, r.get("look"))
                people.note_sex(c, r.get("sex"), r.get("sex_shown_by"), r.get("sex_why"))
                if r.get("look") and not c.get("look"):
                    c["look"] = people.clean_look(r["look"])
                if r.get("role"):
                    c["role"] = r["role"]
        story = data.get("story_so_far") or story
        answered = fix_page_labels(data.get("pages") or [], [b["label"] for b in batch])
        got = {str(p.get("page")) for p in answered}
        # A page the answer left out is sent again (at the front of the queue, so pages stay in
        # order); after MISSING_PAGE_RETRIES it is recorded as unanswered.
        again = []
        for b in batch:
            if b["label"] in got:
                continue
            missed[b["label"]] = missed.get(b["label"], 0) + 1
            if missed[b["label"]] <= MISSING_PAGE_RETRIES:
                again.append(b["name"])
            else:
                answered.append({"page": b["label"], "kind": "other", "panels": [], "error": "unanswered"})
        if again:
            print(f"  answer left out {[page_label(n) for n in again]}; sending again", file=sys.stderr)
            queue = again + queue
        for p in answered:
            for pan in p.get("panels") or []:
                pan["dialogue"] = [d for d in pan.get("dialogue") or [] if isinstance(d, dict) and (d.get("text") or "").strip()]
            pages.append(p)
            jl.write(json.dumps(p, ensure_ascii=False) + "\n")
            jl.flush()
            if p.get("panels"):
                last_panel = p["panels"][-1]
        st = {"pages": [b["label"] for b in batch], "seconds": round(dt, 1),
              "prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens"),
              "image_px": [b["size"] for b in batch]}
        stats.append(st)
        print(f"  {st}", file=sys.stderr)
        json.dump({"cast": cast, "story": story, "stats": stats}, open(spath, "w"), ensure_ascii=False)
    jl.close()
    # Book order (a page sent again comes back after the page sent with it).
    order = {page_label(n): k for k, n in enumerate(names)}
    pages.sort(key=lambda p: order.get(str(p.get("page")), len(order)))

    if magi:
        changed = people.look_at_hair(args.cbz, magi, pages, cast)
        if changed:
            print(f"hair color put right from the pictures: {', '.join(changed)}", file=sys.stderr)
    remap, merge_log = find_merges(args, pages, cast) if not args.no_merge else ({}, [])
    if remap:
        print(f"merged IDs: {remap}", file=sys.stderr)
        pages = apply_merges(pages, remap)
        for drop, keep in remap.items():
            people.merge_into(cast, drop, keep)
    if magi and not args.no_merge:
        remap, same_log = people.find_same(lambda messages, n: chat(args, messages, n), args.cbz, magi, pages, cast)
        merge_log += same_log
        if remap:
            print(f"merged IDs (one person by picture): {remap}", file=sys.stderr)
            pages = apply_merges(pages, remap)
            for drop, keep in remap.items():
                people.merge_into(cast, drop, keep)
    sex_seen = people.finish(cast)
    pages = infer_name_evidence(pages)
    assigned, report = resolve_names(pages)
    report["role_matches"] = []
    # Crops from Magi boxes, then series IDs. A person with no name on these pages can still
    # match an earlier chapter's head crop. The registry itself is updated by build-cbz-summary
    # after the synopsis exists (series_links.json is the handoff).
    import series_cast
    raw_lines = {}
    for p in pages:
        for pan in p.get("panels") or []:
            for d in pan.get("dialogue") or []:
                cid = base_id(d.get("speaker") or "")
                if cid:
                    raw_lines[cid] = raw_lines.get(cid, 0) + 1
    chapter_cast = {cid: dict(c, name=assigned.get(cid)) for cid, c in cast.items()}
    crops = series_cast.chapter_crops(args.cbz, magi, pages) if magi else {}
    sigs = {cid: [series_cast.signature(im) for im in images] for cid, images in crops.items()}
    conflicts = []
    chapter_title = next((p.get("chapter_title") for p in pages if p.get("chapter_title")), "")
    # Crop comparison is a separate command. A same-person answer is not a link:
    # on real pages it accepts different people, so it cannot decide an ID by itself.
    links = (series_cast.match_chapter(prior_doc, chapter_cast, raw_lines, crop_sigs=sigs,
                                       conflicts=conflicts, hints=series_hints, title=chapter_title,
                                       series_name=series_name, author=author)
             if prior_doc else {})
    _safe, links = series_cast.apply_review(pages, chapter_cast, links, conflicts)
    if conflicts:
        print(f"series cast: {len(conflicts)} link(s) left for review", file=sys.stderr)
    if links:
        filled = series_cast.apply_series_names(chapter_cast, prior_doc, links)
        for cid, person in filled.items():
            if person.get("name") and cid not in assigned:
                assigned[cid] = person["name"]
            if person.get("series_id"):
                cast.setdefault(cid, {})["series_id"] = person["series_id"]
        pages = series_cast.stamp_pages(pages, links)
    evidence = {}
    for p in pages:
        for e in p.get("name_evidence") or []:
            cid = base_id(e.get("who"))
            if not cid:
                continue
            evidence.setdefault(cid, []).append(
                {k: e.get(k) for k in ("kind", "name", "quote") if e.get(k)})
    series_cast.write_chapter_record(args.out, crops, links, sigs, evidence=evidence, conflicts=conflicts)
    report["series_links"] = links
    report["series_conflicts"] = conflicts
    report["cast"] = cast
    report["merges"] = merge_log
    report["sex_seen"] = sex_seen
    json.dump(report, open(os.path.join(args.out, "names.json"), "w"), indent=2, ensure_ascii=False)
    print(f"names: {assigned or 'none resolved'}", file=sys.stderr)
    raw_cast = {cid: dict(c, name=assigned.get(cid)) for cid, c in cast.items()}
    named = apply_names(pages, assigned, cast)
    named, cast_named = display_names(named, raw_cast)
    with open(os.path.join(args.out, "pages.jsonl"), "w") as f:
        for p in named:
            f.write(json.dumps(p, ensure_ascii=False) + "\n")
    summary = {"source": os.path.basename(args.cbz), "page_count": len(names),
               "cast": cast_named, "raw_cast": raw_cast,
               "story_so_far": story, "calls": stats,
               "total_seconds": round(sum(s["seconds"] for s in stats), 1),
               "total_prompt_tokens": sum(s["prompt_tokens"] or 0 for s in stats),
               "total_completion_tokens": sum(s["completion_tokens"] or 0 for s in stats)}
    write_summary(args, named, summary["cast"], summary)
    # story_so_far uses appearance IDs, so it cannot name anyone. The finished synopsis can.
    synopsis = ((summary.get("index") or {}).get("synopsis") or "")
    assigned, role_notes = align_synopsis(assigned, cast, synopsis)
    report["role_matches"] = role_notes
    if any(note.get("applied") for note in role_notes):
        for cid, name in assigned.items():
            if cid in cast:
                cast[cid]["name"] = name
        summary["raw_cast"] = {cid: dict(c, name=assigned.get(cid)) for cid, c in cast.items()}
        named = apply_names(pages, assigned, cast)
        named, summary["cast"] = display_names(named, summary["raw_cast"])
        with open(os.path.join(args.out, "pages.jsonl"), "w") as f:
            for page in named:
                f.write(json.dumps(page, ensure_ascii=False) + "\n")
        md = render(named)
        if summary.get("index") and not summary.get("index_error"):
            md += "\n" + render_summary(summary["index"], summary["cast"], line_counts(named))
        open(os.path.join(args.out, "screenplay.md"), "w").write(md)
        json.dump(summary, open(os.path.join(args.out, "summary.json"), "w"), indent=2, ensure_ascii=False)
        json.dump(report, open(os.path.join(args.out, "names.json"), "w"), indent=2, ensure_ascii=False)
    print(f"done: {summary['total_seconds']}s, {summary['total_prompt_tokens']} prompt tok", file=sys.stderr)


def summary_only(args):
    """Redo only the story summary of a finished run (OUT/pages.jsonl + OUT/summary.json)."""
    named = [json.loads(line) for line in open(os.path.join(args.out, "pages.jsonl"))]
    summary = json.load(open(os.path.join(args.out, "summary.json")))
    named, summary["cast"] = display_names(named, summary.get("cast") or {})
    with open(os.path.join(args.out, "pages.jsonl"), "w") as f:
        for page in named:
            f.write(json.dumps(page, ensure_ascii=False) + "\n")
    write_summary(args, named, summary.get("cast") or {}, summary)
    print(f"summary: {summary.get('synopsis_seconds')}s, {len((summary.get('index') or {}).get('scenes') or [])} scenes",
          file=sys.stderr)


if __name__ == "__main__":
    main()
