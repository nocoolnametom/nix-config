"""Normalize the Tags in CBZ ComicInfo.xml files against a tag vocabulary, and repair
metadata known to be wrong. Nothing is written without --write.

  normalize-cbz-tags --vocabulary V.json --rules R.json [--fixes F.json] [--fill F.json] \\
      [--tag-only] [--report OUT.jsonl] [--limit N] [--write] PATH...

PATH is a .cbz file or a folder (searched recursively). Both data files live outside this
package.

Vocabulary: the format at the top of build-cbz-summary's tags.py, plus two optional keys:
  "remove_from_tags_only"  values dropped from Tags but left alone in Genre
  "pending_removal"        {value: reason}; kept as they are, and counted in the totals

Rules:
  {"hold": {"tags": ["<regex>", ...],       # a book with a matching tag is left alone
            "text": ["<regex>", ...],       # the same for its title, series, folder and summary
            "ignore_text": ["<regex>", ...]},   # optional: cut from that text first
   "move": {"<tag>": {"field": "SeriesGroup", "values": ["<value>", ...]}},   # optional:
                                            # record a dropped tag in another comma list
   "batches": [{"when": {"<field>": "<value>", ...},    # optional: correct a badly imported
                "set": {"<field>": "<value>", ...},    # batch: where every "when" field has
                "creator_prefix": "<text>"}],          # that value, set these fields and cut
                                                       # the prefix from creator names
   "wrong": [{"web": "<url>", "summary": "<text>", "tags": ["<tag>", ...],
              "credit": "<name>"}]}         # optional: metadata copied onto the wrong books
"hold" is required: say {"tags": [], "text": []} to hold nothing.

A book whose Web is a "wrong" rule's url loses that Web, and its Summary, Tags and creator
fields where they equal the rule's. Fixes then supply the right values:
  {"<path ending>": {"Web": "...", "Summary": "...", "Writer": "...", "Tags": ["...", ...]}}
A fix applies only to a book whose metadata a "wrong" rule matched. The hold rules are
checked on what the book would say after the repair as well as on what it says now.

Fill data supplies values for fields a book has left empty, and never replaces one it has:
  {"<path ending>": {"Web": "...", "Summary": "...", "Writer": "...", "Tags": ["...", ...]}}
Any of FILLABLE may be given. Filled tags go through the vocabulary like the book's own, and
the hold rules see the filled values too.

Tags written by a list that lost its structure are put back together: "- Green Tea" and the
run "Green", "Tea" are both "Green Tea" when the vocabulary knows that name. Values it does
not know are kept and reported. Genre changes only through "move" and "batches".

With --tag-only, strip tag bullets, apply vocabulary aliases and canonical spelling, and
merge duplicates caused by those changes. Other fields, removals and implied tags are left
alone. Hold rules still apply. This mode cannot be combined with --fixes or --fill.

The report has one JSON line per changed, held or failed book. With --write it also holds the
old ComicInfo.xml, so a change can be undone; --write therefore needs --report.
"""
import argparse
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import comicinfo  # noqa: E402
import tags  # noqa: E402

NOTE_PREFIX = "normalize-cbz-tags:"
CREATORS = ("Writer", "Penciller", "Inker", "CoverArtist")
FILLABLE = ("Web", "Summary", "Publisher", "Tags") + CREATORS


def load_rules(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    hold = data.get("hold")
    if not isinstance(hold, dict) or not all(isinstance(hold.get(k), list) for k in ("tags", "text")):
        raise ValueError(f'{path}: needs "hold" with "tags" and "text" lists')

    def compiled(patterns):
        return [re.compile(p, re.IGNORECASE) for p in patterns]

    return {"tags": compiled(hold["tags"]), "text": compiled(hold["text"]),
            "ignore": compiled(hold.get("ignore_text") or []),
            "move": {tags.key(k): v for k, v in (data.get("move") or {}).items()},
            "batches": data.get("batches") or [], "wrong": data.get("wrong") or []}


def load_vocabulary(path):
    vocab = tags.load_vocab(path)
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    vocab["tags_only"] = {tags.key(v) for v in data.get("remove_from_tags_only") or []}
    vocab["pending"] = {tags.key(v) for v in data.get("pending_removal") or {}}
    known = set(vocab["lookup"]) | vocab["removed"] | vocab["tags_only"] | vocab["pending"]
    clash = vocab["tags_only"] & set(vocab["lookup"])
    if clash:
        raise tags.VocabularyError(f"{path}: both a tag and in remove_from_tags_only: {sorted(clash)}")
    vocab["phrases"] = {k for k in known if " " in k}
    return vocab


def tag_values(text, phrases):
    """The values of a Tags field, without list bullets and with split phrases rejoined."""
    values = [re.sub(r"^-\s+", "", v.strip()).strip() for v in re.split(r"[,\n]", text or "")]
    values = [v for v in values if v]
    longest = max((len(p.split(" ")) for p in phrases), default=1)
    out, i = [], 0
    while i < len(values):
        for n in range(min(longest, len(values) - i), 1, -1):
            run = values[i:i + n]
            # Only single words are pieces: "X-Ray" or "Green Tea" is already whole.
            if all(" " not in v for v in run) and tags.key(" ".join(run)) in phrases:
                out.append(" ".join(run))
                i += n
                break
        else:
            out.append(values[i])
            i += 1
    return out


def held(rules, fields, values, folder):
    """Why the book is left alone, or None."""
    for value in values:
        for rx in rules["tags"]:
            if rx.search(value):
                return f"tag {value!r}"
    summary = (fields.get("Summary") or "").split(comicinfo.MARKER)[0]
    text = "\n".join((fields.get("Series") or "", fields.get("Title") or "", folder, summary))
    for rx in rules["ignore"]:
        text = rx.sub(" ", text)
    for rx in rules["text"]:
        found = rx.search(text)
        if found:
            return f"text {found.group(0)!r}"
    return None


def repair(rules, fields, fix, phrases):
    """({field: new value} for the false fields, whether a "wrong" rule matched)."""
    web = (fields.get("Web") or "").strip()
    rule = next((r for r in rules["wrong"] if web and r.get("web") == web), None)
    if not rule:
        return {}, False
    new = {"Web": ""}
    if rule.get("summary") and (fields.get("Summary") or "").strip() == rule["summary"]:
        new["Summary"] = ""
    if rule.get("tags") and {tags.key(v) for v in tag_values(fields.get("Tags"), phrases)} == \
            {tags.key(v) for v in rule["tags"]}:
        new["Tags"] = ""
    credited = [c for c in CREATORS if rule.get("credit") and (fields.get(c) or "").strip() == rule["credit"]]
    new.update({c: "" for c in credited})
    for field, value in (fix or {}).items():
        if field == "Writer":
            new.update({c: value for c in credited})
        elif field == "Tags":
            new["Tags"] = ", ".join(value)
        elif field in ("Web", "Summary"):
            if field == "Web" or field in new:
                new[field] = value
        else:
            raise ValueError(f"a fix cannot set {field}")
    return new, True


def correct_batch(rules, fields):
    """{field: new value} from the first "batches" rule the book matches."""
    for rule in rules["batches"]:
        when = rule.get("when")
        if not when or any((fields.get(f) or "").strip() != v for f, v in when.items()):
            continue
        new = dict(rule.get("set") or {})
        prefix = rule.get("creator_prefix")
        for c in CREATORS:
            if prefix and fields.get(c, "").startswith(prefix):
                new[c] = fields[c][len(prefix):]
        return new
    return {}


def fill_empty(fields, fill):
    """{field: value} from the fill data, for the fields that are empty."""
    new = {}
    for field, value in (fill or {}).items():
        if field not in FILLABLE:
            raise ValueError(f"fill data cannot set {field}")
        if field == "Tags":
            value = ", ".join(value)
        if value.strip() and not (fields.get(field) or "").strip():
            new[field] = value
    return new


def plan_tag_only(old_xml, vocab, rules, folder):
    """Plan vocabulary spelling corrections in Tags without other metadata repairs."""
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
    root = ET.fromstring(old_xml, parser=parser)
    elements = root.findall("Tags")
    if len(elements) > 1 or (elements and len(elements[0])):
        raise ValueError("Tags must be a single plain-text element")
    fields = {el.tag: el.text or "" for el in root if isinstance(el.tag, str)}
    original = fields.get("Tags", "")
    reason = held(rules, fields, tag_values(original, vocab["phrases"]), folder)
    if reason:
        return {"status": "held", "reason": reason}, None

    items, transformed, unknown = [], set(), []
    for value in re.split(r"[,\n]", original):
        value = value.strip()
        if not value:
            continue
        clean = re.sub(r"^-\s+", "", value).strip()
        key = tags.key(clean)
        name = vocab["lookup"].get(key, clean)
        if key not in vocab["lookup"] and key not in vocab["removed"] and key not in vocab["tags_only"]:
            unknown.append(name)
        if name != value:
            transformed.add(name.casefold())
        items.append(name)
    if not transformed:
        return {"status": "same"}, None
    names, seen = [], set()
    for name in items:
        key = name.casefold()
        if key in seen and key in transformed:
            continue
        seen.add(key)
        names.append(name)
    new = ", ".join(names)
    if new == original:
        return {"status": "same"}, None
    elements[0].text = new
    xml = ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"
    return {"status": "changed", "repaired": False, "fixed": False, "filled": [],
            "changes": {"Tags": (original, new)}, "dropped": [], "implied": [], "unknown": unknown}, xml


def plan(old_xml, vocab, rules, fix, folder, fill=None):
    """(result, new xml): result is {"status": "held"|"same"|"changed", ...}."""
    root = ET.fromstring(old_xml)
    fields = {el.tag: el.text or "" for el in root}
    phrases = vocab["phrases"]
    repaired, wrong = repair(rules, fields, fix, phrases)
    filled = fill_empty({**fields, **repaired}, fill)
    repaired.update(filled)
    after = {**fields, **repaired}
    # A false summary says nothing about this book; its own tags and title still do.
    now = {**fields, "Summary": ""} if repaired.get("Summary") is not None and wrong else fields
    reason = (held(rules, now, tag_values(fields.get("Tags"), phrases), folder)
              or held(rules, after, tag_values(after.get("Tags"), phrases), folder))
    if reason:
        return {"status": "held", "reason": reason}, None

    values = tag_values(after.get("Tags"), phrases)
    dropped = [v for v in values if tags.key(v) in vocab["tags_only"]]
    change = tags.plan(vocab, {"Tags": [v for v in values if tags.key(v) not in vocab["tags_only"]]})
    dropped += change["dropped"]
    want = {**repaired, **correct_batch(rules, after)}
    new_tags = change["fields"]["Tags"] + change["fields"]["Genre"]
    if new_tags != tags.split_values(fields.get("Tags")):
        want["Tags"] = ", ".join(new_tags)
    for value in dropped:
        move = rules["move"].get(tags.key(value))
        if move:
            have = tags.split_values(want.get(move["field"], fields.get(move["field"])))
            extra = [v for v in move["values"] if tags.key(v) not in {tags.key(h) for h in have}]
            if extra:
                want[move["field"]] = ", ".join(have + extra)
    changes = {f: (fields.get(f, ""), v) for f, v in want.items() if fields.get(f, "") != v}
    if not changes:
        return {"status": "same"}, None
    note = f"{NOTE_PREFIX} vocabulary {vocab['version']} ({vocab['sha']})"
    notes = [n for n in fields.get("Notes", "").splitlines() if n.strip() and not n.startswith(NOTE_PREFIX)]
    for field, value in {**{f: v for f, (_, v) in changes.items()}, "Notes": "\n".join(notes + [note])}.items():
        el = root.find(field)
        if el is None:
            el = ET.SubElement(root, field)
        el.text = value
    ET.indent(root, "  ")
    xml = ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"
    return {"status": "changed", "repaired": wrong, "fixed": bool(wrong and fix), "filled": sorted(filled), "changes": changes,
            "dropped": dropped, "implied": change["implied"],
            "unknown": [v for _, v in change["unknown"]]}, xml


def books(paths):
    for path in paths:
        if os.path.isfile(path):
            yield path
            continue
        for folder, dirs, files in os.walk(path):
            dirs.sort()
            dirs[:] = [d for d in dirs if d.startswith("..") or not d.startswith(".")]
            for name in sorted(files):
                if name.lower().endswith(".cbz"):
                    yield os.path.join(folder, name)


def fix_for(fixes, path):
    parts = os.path.abspath(path).split(os.sep)
    for i in range(len(parts)):
        found = fixes.get(os.sep.join(parts[i:]))
        if found is not None:
            return found
    return None


def main(argv=None):
    ap = argparse.ArgumentParser(description="Normalize the Tags in CBZ ComicInfo.xml files against a "
                                             "tag vocabulary. Shows what would change unless --write is given.")
    ap.add_argument("paths", nargs="+", metavar="PATH")
    ap.add_argument("--vocabulary", required=True)
    ap.add_argument("--rules", required=True)
    ap.add_argument("--fixes")
    ap.add_argument("--fill", help="values for empty fields only, by path ending")
    ap.add_argument("--tag-only", action="store_true", help="only correct tag prefixes and vocabulary spelling")
    ap.add_argument("--report", help="JSON lines, one per changed, held or failed book (must not exist)")
    ap.add_argument("--limit", type=int, help="stop after this many changed books")
    ap.add_argument("--write", action="store_true", help="change the books (needs --report)")
    ap.add_argument("--verbose", action="store_true", help="print every changed book")
    args = ap.parse_args(argv)
    if args.write and not args.report:
        ap.error("--write needs --report, which keeps the old ComicInfo.xml of every changed book")
    if args.tag_only and (args.fixes or args.fill):
        ap.error("--tag-only cannot be combined with --fixes or --fill")
    try:
        vocab, rules = load_vocabulary(args.vocabulary), load_rules(args.rules)
        fixes = {}
        if args.fixes:
            with open(args.fixes, encoding="utf-8") as f:
                fixes = json.load(f)
        fill = {}
        if args.fill:
            with open(args.fill, encoding="utf-8") as f:
                fill = json.load(f)
        report = open(args.report, "x", encoding="utf-8") if args.report else None
    except (OSError, ValueError, re.error) as e:
        print(f"normalize-cbz-tags: {e}", file=sys.stderr)
        return 2

    totals, dropped, implied, unknown, pending = Counter(), Counter(), Counter(), Counter(), Counter()
    try:
        for path in books(args.paths):
            old_xml = b""
            try:
                old_xml = comicinfo.read(path)
                if not old_xml:
                    totals["without ComicInfo.xml"] += 1
                    continue
                folder = os.path.basename(os.path.dirname(os.path.abspath(path)))
                if args.tag_only:
                    result, xml = plan_tag_only(old_xml, vocab, rules, folder)
                else:
                    result, xml = plan(old_xml, vocab, rules, fix_for(fixes, path), folder, fix_for(fill, path))
            except (OSError, ValueError, zipfile.BadZipFile, ET.ParseError) as e:
                result, xml = {"status": "failed", "error": f"{type(e).__name__}: {e}"}, None
            if xml is not None:
                line = {"path": path, **result}
                if args.write:
                    # On disk before the book changes, so an interrupted run can be undone.
                    line["old_xml"] = old_xml.decode("utf-8", "surrogateescape")
                    report.write(json.dumps(line) + "\n")
                    report.flush()
                    os.fsync(report.fileno())
                    try:
                        comicinfo.replace_xml(path, xml)
                    except (OSError, RuntimeError, zipfile.BadZipFile) as e:
                        result = {"status": "failed", "error": f"{type(e).__name__}: {e}"}
                        report.write(json.dumps({"path": path, **result}) + "\n")
                elif report:
                    report.write(json.dumps(line) + "\n")
            elif result["status"] != "same" and report:
                report.write(json.dumps({"path": path, **result}) + "\n")
            totals[result["status"]] += 1
            if result["status"] == "failed":
                print(f"{path}: {result['error']}", file=sys.stderr)
            if result["status"] != "changed":
                continue
            totals["wrong metadata cleared"] += result["repaired"] and not result["fixed"]
            totals["wrong metadata replaced"] += result["fixed"]
            totals["empty fields filled"] += bool(result["filled"])
            dropped.update(tags.key(v) for v in result["dropped"])
            implied.update(result["implied"])
            for v in result["unknown"]:
                (pending if tags.key(v) in vocab["pending"] else unknown)[tags.key(v)] += 1
            if args.verbose:
                print(path)
                for field, (old, new) in result["changes"].items():
                    print(f"  {field}: {old!r}\n    -> {new!r}")
            if args.limit and totals["changed"] >= args.limit:
                break
    finally:
        if report:
            report.close()
    print("\n".join(f"{n:7} {what}" for what, n in totals.most_common() if n))
    for title, counts in (("dropped", dropped), ("implied tags added", implied),
                          ("waiting for a decision, kept", pending), ("not in the vocabulary, kept", unknown)):
        if counts:
            print(f"{title}: " + ", ".join(f"{k} {n}" for k, n in counts.most_common()))
    if not args.write:
        print("dry run: nothing was written")
    return 1 if totals["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
