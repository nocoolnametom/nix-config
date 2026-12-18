"""Tags from a fixed vocabulary: normalize the tags a book has, find the ones its pages show
but it lacks, and find the ones its pages plainly contradict.

The vocabulary is a JSON file kept outside this package (its path comes from the config):

  {"version": 3,
   "tags": {
     "<Canonical Name>": {
       "description": "<one line: when the tag applies, and what it does not cover>",
       "aliases": ["<other spellings that mean this tag>", ...],      # optional
       "implies": ["<Canonical Name>", ...],                           # optional, transitive
       "excludes": ["<Canonical Name>", ...],   # optional, both ways: never on one book together
       "suggest": true,         # optional, default true; false: never judged from the pages
       "removable": false,      # optional, default false; true: --remove-tags may remove it
       "add": true,             # optional, default true; false: judged, but never added (for
                                # tags that claim an absence: a scene the screenplay missed
                                # must not make a book "without cooking")
       "detect": "double-page"  # optional: found from the pages themselves, not by the model
                                # ("double-page": a page wider than it is tall, a spread)
       "field": "Tags"          # optional, "Tags" (default) or "Genre": where an added tag goes
     }, ...},
   "remove": ["<value dropped wherever it is found>", ...],          # optional
   "remove_from_tags_only": ["<value dropped from Tags, kept in Genre>", ...],   # optional
   "pending_removal": {"<value>": "<why it may go>", ...}}           # optional: kept for now

Names match without regard to case, spaces, hyphens or underscores ("Sci-fi" = "Sci Fi").
A value that is neither a tag, an alias nor in "remove" is unknown: it is kept as it is
and reported, never dropped. Existing values stay in the field they are in (only their
spelling changes); "field" decides only where added tags go.

The model reads the book's screenplay in page chunks, with the synopsis, the cast and the
descriptions of every suggestable tag, and answers per chunk:
  present       tags these pages show, "certain" or "likely", with pages and evidence
  contradicted  tags the book already has whose description these pages rule out (a tag
                for books without cooking, on pages that show cooking); a tag a chunk merely
                does not show is not contradicted
The config's [tags] prompt_rules (a list of lines) are added to the model's rules, for
guidance that depends on the vocabulary.
plan() turns that and the book's current values into the new Tags and Genre.

Only "removable" tags are ever removed: give it to tags that judge the whole book (such as
one for books without cooking), not to details such as an outfit, which
the model can talk itself out of. "excludes" pairs guard those removals:
if the model contradicts both of a pair on one book, neither is removed; a tag found
"certain" removes the book's tag it excludes (with removal on); and a found tag is not added
while the book keeps a tag it excludes.
"""
import hashlib
import json
import re

CONFIDENCE = {"likely": 1, "certain": 2}
DETECTORS = ("double-page",)
WIDE = 1.15  # a page this much wider than tall is a double-page spread
FIELDS = ("Tags", "Genre")
# Screenplay text per tagging call; longer books are split on page boundaries.
CHUNK_CHARS = 60_000


class VocabularyError(ValueError):
    pass


def key(name):
    return re.sub(r"[\s_-]+", " ", str(name)).strip().casefold()


def split_values(text):
    return [v.strip() for v in (text or "").split(",") if v.strip()]


def load_vocab(path):
    with open(path, "rb") as f:
        raw = f.read()
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise VocabularyError(f"{path}: not JSON: {e}")
    vocab = parse_vocab(data, path)
    vocab["sha"] = hashlib.sha256(raw).hexdigest()[:12]
    return vocab


def parse_vocab(data, where="vocabulary"):
    """Check a vocabulary document and index it. Raises VocabularyError naming every problem."""
    errors = []
    if not isinstance(data, dict) or not isinstance(data.get("tags"), dict) or not data["tags"]:
        raise VocabularyError(f"{where}: needs a non-empty \"tags\" object")
    tags, lookup = {}, {}

    def claim(name, canonical, what):
        k = key(name)
        if not k:
            errors.append(f"{canonical}: empty {what}")
        elif lookup.get(k, canonical) != canonical:
            errors.append(f"{what} {name!r} of {canonical!r} is already {lookup[k]!r}")
        else:
            lookup[k] = canonical

    for name, spec in data["tags"].items():
        if not isinstance(spec, dict):
            errors.append(f"{name}: must be an object")
            continue
        entry = {"description": (spec.get("description") or "").strip(),
                 "aliases": list(spec.get("aliases") or []), "implies": list(spec.get("implies") or []),
                 "excludes": list(spec.get("excludes") or []),
                 "suggest": spec.get("suggest", True), "field": spec.get("field", "Tags"),
                 "removable": spec.get("removable", False), "add": spec.get("add", True),
                 "detect": spec.get("detect")}
        if entry["field"] not in FIELDS:
            errors.append(f"{name}: field must be one of {FIELDS}")
        if entry["detect"] not in (None,) + DETECTORS:
            errors.append(f"{name}: detect must be one of {DETECTORS}")
        for flag in ("suggest", "removable", "add"):
            if not isinstance(entry[flag], bool):
                errors.append(f"{name}: {flag} must be true or false")
        if entry["removable"] and not entry["suggest"]:
            errors.append(f"{name}: removable needs suggest (the model must judge it)")
        if entry["suggest"] and not entry["description"] and not entry["detect"]:
            errors.append(f"{name}: a suggested tag needs a description")
        if any(not isinstance(x, str) for x in entry["aliases"] + entry["implies"] + entry["excludes"]):
            errors.append(f"{name}: aliases, implies and excludes must be lists of names")
            continue
        claim(name, name, "name")
        tags[name] = entry
    for name, entry in tags.items():  # names first, so a clash is reported against the alias
        for alias in entry["aliases"]:
            claim(alias, name, "alias")
    for name, entry in tags.items():
        for what in ("implies", "excludes"):
            for target in entry[what]:
                if target not in tags:
                    errors.append(f"{name}: {what} unknown tag {target!r} (use its canonical name)")
        if set(entry["excludes"]) & implied_by(tags, name):
            errors.append(f"{name}: excludes a tag it implies")
    for name, entry in list(tags.items()):
        for target in entry["excludes"]:
            if target in tags and name not in tags[target]["excludes"]:
                tags[target]["excludes"].append(name)
    removed, tags_only = set(), set()
    for what, into in (("remove", removed), ("remove_from_tags_only", tags_only)):
        for value in data.get(what) or []:
            if key(value) in lookup:
                errors.append(f"{what}: {value!r} is also the tag or alias {lookup[key(value)]!r}")
            into.add(key(value))
    pending = {key(v) for v in data.get("pending_removal") or {}}
    if errors:
        raise VocabularyError(f"{where}:\n  " + "\n  ".join(errors))
    return {"version": data.get("version"), "tags": tags, "lookup": lookup, "removed": removed,
            "tags_only": tags_only, "pending": pending, "sha": None}


def implied_by(tags, name):
    out, todo = set(), [name]
    while todo:
        for target in (tags.get(todo.pop()) or {}).get("implies", []):
            if target in tags and target not in out:
                out.add(target)
                todo.append(target)
    return out


def implied(vocab, names):
    """names plus everything they imply, transitively."""
    out, todo = set(names), list(names)
    while todo:
        for target in vocab["tags"][todo.pop()]["implies"]:
            if target not in out:
                out.add(target)
                todo.append(target)
    return out


def normalize(vocab, fields):
    """Read the book's current {field: [values]}.

    Returns canonical (tags in first-seen order), unknown [(field, value)], dropped (values
    on the remove list), renamed [(field: value, canonical)] for values spelled otherwise, and
    items: per field, its values in order as ("tag", canonical) or ("unknown", value)."""
    canonical, unknown, dropped, renamed = [], [], [], []
    items = {field: [] for field in FIELDS}
    for field in FIELDS:
        for value in fields.get(field) or []:
            k = key(value)
            if k in vocab["removed"] or (field == "Tags" and k in vocab.get("tags_only", ())):
                dropped.append(value)
                continue
            if k in vocab["lookup"]:
                name = vocab["lookup"][k]
                if value != name:
                    renamed.append((f"{field}: {value}", name))
                if name not in canonical:
                    canonical.append(name)
                item = ("tag", name)
            else:
                if (field, value) not in unknown:
                    unknown.append((field, value))
                item = ("unknown", value)
            if item not in items[field]:
                items[field].append(item)
    return {"canonical": canonical, "unknown": unknown, "dropped": dropped, "renamed": renamed, "items": items}


def plan(vocab, fields, found=None, min_confidence="certain", remove_contradicted=False):
    """The book's new {field: [values]} and what changed.

    found is find()'s result (None: only normalize). Tags found present at min_confidence or
    above are added, unless the book keeps a tag they exclude ("blocked"). With
    remove_contradicted, contradicted tags are removed, and so are tags that a tag found
    "certain" excludes, except: both of an excluding pair contradicted, or both found, removes
    neither ("conflicts"); a tag that stays implies it ("kept"). Implied tags are always added."""
    norm = normalize(vocab, fields)
    have = list(norm["canonical"])
    found = found or {}
    present = found.get("present") or {}

    def judged(t):
        return t in vocab["tags"] and vocab["tags"][t]["suggest"]

    def conf(t):
        return CONFIDENCE.get((present.get(t) or {}).get("confidence"), 0)

    def ex(t):
        return vocab["tags"][t]["excludes"]

    def removable(t):
        return judged(t) and vocab["tags"][t]["removable"]

    removing, conflicts, held = {}, [], set()
    if remove_contradicted:
        contra = {t for t in (found.get("contradicted") or {}) if t in have and removable(t)}
        for t in sorted(contra):
            clash = sorted(u for u in ex(t) if u in contra)
            if clash:
                held.add(t)
                if t < clash[0]:
                    conflicts.append(f"{t} and {clash[0]} are both contradicted")
            else:
                removing[t] = None  # contradicted
        for t in have:
            if t in removing or t in held or not removable(t):
                continue
            by = sorted(u for u in ex(t) if conf(u) == CONFIDENCE["certain"])
            if by and conf(t) == CONFIDENCE["certain"]:
                conflicts.append(f"{t} and {by[0]} are both found")
            elif by:
                removing[t] = by[0]  # excluded by a tag found certain
    staying = [t for t in have if t not in removing]
    added, blocked = [], []
    for t in sorted(present):
        if not judged(t) or not vocab["tags"][t]["add"] or t in have or conf(t) < CONFIDENCE[min_confidence]:
            continue
        clash = [u for u in ex(t) if u in staying or u in added]
        if clash:
            blocked.append((t, clash[0]))
        else:
            added.append(t)
    stay = staying + added
    closure = implied(vocab, stay)
    kept = sorted(t for t in removing if t in closure)
    removed = sorted(t for t in removing if t not in closure)
    extra = sorted(t for t in closure if t not in stay and t not in kept and t not in have)
    final = [t for t in have if t not in removed] + added + extra
    out = {field: [v for kind, v in norm["items"][field] if kind == "unknown" or v not in removed]
           for field in FIELDS}
    for t in added + extra:
        out[vocab["tags"][t]["field"]].append(t)
    return {"fields": out, "tags": final, "added": added, "implied": extra, "removed": removed,
            "why_removed": {t: removing[t] for t in removed}, "kept": kept, "conflicts": conflicts,
            "blocked": blocked, "dropped": norm["dropped"], "renamed": norm["renamed"],
            "unknown": norm["unknown"], "pending": sorted(vocab.get("pending", ())),
            "never_added": sorted(t for t in present if t in vocab["tags"] and not vocab["tags"][t]["add"]),
            "not_removable": sorted(t for t in have if t in vocab["tags"] and not vocab["tags"][t]["removable"]),
            "remove_contradicted": remove_contradicted}


TAG_PROMPT = """You tag a manga {unit} from a machine-made screenplay of its pages.

Story synopsis: {synopsis}
Cast: {cast}

Screenplay ({part}pages {first} to {last}):

{text}

TAG LIST (name: when it applies). Use only these names, and only when the description fits:
{tag_list}

The book already has these tags: {existing}

TASK: Reply with this JSON only:
{{"present": [{{"tag": "<name from the TAG LIST>", "confidence": "certain or likely", "pages": "<the pages that show it>", "evidence": "<one sentence: what on those pages fits the description>"}}],
 "contradicted": [{{"tag": "<one of the book's tags>", "pages": "<pages>", "evidence": "<one sentence: what on those pages the tag's description rules out>"}}]}}
Rules:
- "present": every tag from the TAG LIST these pages show, the book's own tags included. "certain" when the screenplay states it plainly, "likely" when it only suggests it. Judge only from the screenplay and the synopsis, not from the title.
- A tag is for what the pages show happening or being. Something a character only thinks about, fantasizes about, wishes for, fears or jokes about does not count.
{rules}- "contradicted": only a tag the book already has whose description these pages plainly rule out, such as a tag for books without cooking on pages that show cooking. A tag these pages simply do not show is not contradicted: leave it out. Leave out tags that are not in the TAG LIST.
- Empty lists are fine."""


def asked(t):
    """Whether the model judges this tag (suggestable, and not found by a detector)."""
    return t["suggest"] and not t["detect"]


def tag_list(vocab):
    return "\n".join(f"- {name}: {t['description']}" for name, t in sorted(vocab["tags"].items())
                     if asked(t))


def detect(vocab, page_sizes):
    """{tag: finding} for the vocabulary's detector tags. page_sizes: [(label, width, height)]."""
    out = {}
    for name, t in vocab["tags"].items():
        if t["suggest"] and t["detect"] == "double-page":
            wide = [label for label, w, h in page_sizes if h and w > WIDE * h]
            if wide:
                out[name] = {"confidence": "certain", "pages": ", ".join(wide),
                             "evidence": f"{len(wide)} double-width page(s)", "detected": True}
    return out


def chunks(named, render, limit=CHUNK_CHARS):
    """Pages in order, grouped so each group's rendered text stays under limit chars."""
    out, cur, size = [], [], 0
    for p in named:
        t = render([p])
        if cur and size + len(t) > limit:
            out.append(cur)
            cur, size = [], 0
        cur.append((p, t))
        size += len(t)
    if cur:
        out.append(cur)
    return out


def _merge_item(store, name, item):
    pages = str(item.get("pages") or "").strip()
    evidence = str(item.get("evidence") or "").strip()
    conf = item.get("confidence") if item.get("confidence") in CONFIDENCE else "likely"
    old = store.get(name)
    if old is None:
        store[name] = {"confidence": conf, "pages": pages, "evidence": evidence}
        return
    if CONFIDENCE[conf] > CONFIDENCE[old["confidence"]]:
        old["confidence"], old["evidence"] = conf, evidence or old["evidence"]
    if pages and pages not in old["pages"].split(", "):
        old["pages"] = ", ".join(p for p in (old["pages"], pages) if p)


def find(vocab, existing, synopsis, cast, named, render, call, chunk_chars=CHUNK_CHARS, rules=()):
    """Ask the model, chunk by chunk, which tags the book shows and which of its existing
    (canonical) tags it contradicts. call(prompt, what) returns the parsed JSON answer.
    rules: extra rule lines for the prompt (the config's [tags] prompt_rules)."""
    extra = "".join(f"- {r.strip()}\n" for r in rules if str(r).strip())
    allowed = {k: n for k, n in vocab["lookup"].items() if asked(vocab["tags"][n])}
    judged = [t for t in existing if asked(vocab["tags"][t])]
    present, contradicted = {}, {}
    groups = chunks(named, render, chunk_chars)
    unit = "volume" if len(named) > 60 else "chapter"
    for k, group in enumerate(groups):
        part = "" if len(groups) == 1 else f"part {k + 1} of {len(groups)}: "
        prompt = TAG_PROMPT.format(unit=unit, synopsis=synopsis or "(none)", cast=cast or "unknown",
                                   part=part, first=group[0][0].get("page"), last=group[-1][0].get("page"),
                                   text="".join(t for _, t in group), tag_list=tag_list(vocab),
                                   existing=", ".join(judged) or "none", rules=extra)
        data = call(prompt, f"tags {k + 1}/{len(groups)}")
        for item in data.get("present") or []:
            name = allowed.get(key(item.get("tag"))) if isinstance(item, dict) else None
            if name:
                _merge_item(present, name, item)
        for item in data.get("contradicted") or []:
            name = allowed.get(key(item.get("tag"))) if isinstance(item, dict) else None
            # Only the book's own tags, and only with something to show for it.
            if name in judged and str(item.get("evidence") or "").strip():
                _merge_item(contradicted, name, dict(item, confidence="certain"))
    return {"present": present, "contradicted": contradicted, "reviewed": judged, "calls": len(groups)}


def reusable(cached, vocab, summary_sha, existing):
    """Whether an earlier find() result (tags.json) still answers for this book: same
    vocabulary and summary, and every tag it has now was either reviewed then or found
    present then or implied by those (so tags written by the last run don't force a new pass)."""
    if not cached or cached.get("vocabulary_sha") != vocab["sha"] or cached.get("summary_sha") != summary_sha:
        return False
    known = implied(vocab, [t for t in set(cached.get("reviewed") or []) | set(cached.get("present") or {})
                            if t in vocab["tags"]])
    return all(t in known for t in existing if asked(vocab["tags"][t]))


def vocab_pending(change):
    return set(change.get("pending") or ())


def report(change, found=None, verb="would"):
    """Readable lines describing a plan() result."""
    found = found or {}
    lines = []

    def why(store, t):
        f = (found.get(store) or {}).get(t) or {}
        bits = [b for b in (f.get("confidence") if store == "present" else None,
                            f"pp. {f['pages']}" if f.get("pages") else None) if b]
        tail = f" ({', '.join(bits)})" if bits else ""
        return f"{t}{tail}: {f['evidence']}" if f.get("evidence") else t + tail

    for t in change["added"]:
        lines.append(f"{verb} add {why('present', t)}")
    for t in change["implied"]:
        lines.append(f"{verb} add {t} (implied)")
    for t in change["removed"]:
        by = change["why_removed"][t]
        lines.append(f"{verb} remove " + (f"{t}, excluded by {why('present', by)}" if by
                                          else why("contradicted", t)))
    for c in change["conflicts"]:
        lines.append(f"not removed, needs a person: {c}")
    for t, u in change["blocked"]:
        lines.append(f"not added {why('present', t)} -- the book keeps {u}, which it excludes")
    for t in change["kept"]:
        lines.append(f"kept {t} although contradicted: a remaining tag implies it")
    for v in change["dropped"]:
        lines.append(f"{verb} drop {v} (the vocabulary removes it)")
    for old, new in change["renamed"]:
        lines.append(f"{verb} rename {old} -> {new}")
    for field, v in change["unknown"]:
        if key(v) in vocab_pending(change):
            lines.append(f"{field} value kept, waiting for a decision: {v}")
        else:
            lines.append(f"unknown {field} value kept: {v}")
    unadded = [t for t, f in (found.get("present") or {}).items()
               if t not in change["tags"] and f.get("confidence") == "likely" and t not in change["never_added"]]
    for t in sorted(unadded):
        lines.append(f"not added (only likely) {why('present', t)}")
    for t in sorted(t for t in found.get("contradicted") or {} if t in change["tags"]):
        if t in change["not_removable"]:
            lines.append(f"contradicted, kept (not removable) {why('contradicted', t)}")
        elif not change["remove_contradicted"]:
            lines.append(f"contradicted, not removed (use --remove-tags) {why('contradicted', t)}")
    return lines
