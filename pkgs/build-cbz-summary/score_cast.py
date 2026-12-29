"""Score screenplay names and cross-chapter links against a confirmed list.

Reads .screenplay JSON. Never writes into the library folder. --rerun copies the
screenplays to a temporary directory, reruns naming and linking there, and scores
that copy.

  python3 -I pkgs/build-cbz-summary/score_cast.py FOLDER EXPECTED.json [--rerun]

Chapters are keyed by a path relative to FOLDER, so two folders can both contain
c01.json. A person may be named by appearance ID or by a quoted line, because IDs
change when a chapter is reread.

A link is correct only when every listed appearance shares one series ID and that
ID belongs to nobody else. Two of three is partial. One person split across two
IDs is a missed link. Two people on one ID is a wrong merge, which is worse.
"""
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import screenplay  # noqa: E402
import series_cast  # noqa: E402


def load_expected(path):
    with open(path) as f:
        doc = json.load(f)
    return doc.get("chapters") or {}, doc.get("links") or []


def chapter_files(folder):
    """{path relative to folder: absolute path}. A repeated file name stays distinct."""
    out = {}
    for dirpath, _dirs, files in os.walk(folder):
        if os.path.basename(dirpath) != ".screenplay":
            continue
        for name in files:
            if name.endswith(".json") and not name.startswith("."):
                full = os.path.join(dirpath, name)
                out[os.path.relpath(full, folder)] = full
    return out


def _find(files, key):
    if key in files:
        return files[key]
    matches = [path for rel, path in files.items()
               if rel == key or rel.endswith("/" + key) or os.path.basename(rel) == key]
    return matches[0] if len(matches) == 1 else None


def id_for_quote(summary, quote, page=""):
    """The speaker of a quoted line, or None when that line is not in the chapter."""
    for record in summary.get("pages") or []:
        if page and page not in str(record.get("page")):
            continue
        for pan in record.get("panels") or []:
            for line in pan.get("dialogue") or []:
                if quote and quote in (line.get("text") or ""):
                    return screenplay.base_id(line.get("speaker_id") or line.get("speaker"))
    return None


def _people(expected):
    """[(locator, name)] from an ID map, plus quoted lines under "quotes"."""
    if not isinstance(expected, dict):
        return []
    people = [(cid, name) for cid, name in expected.items() if cid != "quotes" and isinstance(name, str)]
    for row in expected.get("quotes") or []:
        people.append((("quote", row.get("quote") or "", row.get("page") or ""), row.get("name")))
    return people


def stored_names(summary):
    cast = summary.get("cast") or {}
    raw = summary.get("raw_cast") or {}
    names = {}
    for cid in set(cast) | set(raw):
        person = cast.get(cid) if isinstance(cast.get(cid), dict) else {}
        raw_person = raw.get(cid) if isinstance(raw.get(cid), dict) else {}
        names[cid] = person.get("name") or raw_person.get("name")
    return names


def series_of(summary):
    found = {}
    for key in ("cast", "raw_cast"):
        for cid, person in (summary.get(key) or {}).items():
            if isinstance(person, dict) and person.get("series_id"):
                found[cid] = person["series_id"]
    return found


def score(folder, expected_path):
    chapters, links = load_expected(expected_path)
    files = chapter_files(folder)
    rows = []
    loaded = {}
    for name, expected in chapters.items():
        path = _find(files, name)
        if not path:
            rows.append((name, "MISSING FILE", "", "", "missing"))
            continue
        with open(path) as f:
            summary = json.load(f)
        loaded[name] = summary
        got = stored_names(summary)
        for locator, want in _people(expected):
            cid = id_for_quote(summary, locator[1], locator[2]) if isinstance(locator, tuple) else locator
            have = got.get(cid) if cid else None
            if not cid or not have:
                kind = "missing"
            elif have.casefold() == want.casefold():
                kind = "correct"
            else:
                kind = "wrong"
            rows.append((name, cid or locator, want, have or "", kind))
    owners, appearances = {}, {}
    for person, *members in links:
        found = []
        for member in members:
            chapter, _, rest = member.partition(":")
            path = _find(files, chapter)
            rel = next((r for r, p in files.items() if p == path), chapter) if path else chapter
            summary = loaded.get(rel)
            if summary is None and path:
                with open(path) as f:
                    summary = json.load(f)
                loaded[rel] = summary
            if rest[:1] in "\"'":
                cid = id_for_quote(summary, rest.strip("\"'")) if summary else None
            else:
                cid = rest
            sid = series_of(summary).get(cid) if summary and cid else None
            if sid:
                # S1 in one series is not S1 in another.
                sid = rel.split("/.screenplay/")[0] + ":" + sid
            found.append(sid)
            if sid:
                owners.setdefault(sid, set()).add(person)
        # Two people can share a display name. The book of the first appearance keeps them apart.
        appearances[(person, members[0] if members else "")] = (person, members, found)
    link_rows = []
    for _key, (person, members, found) in appearances.items():
        present = [sid for sid in found if sid]
        if any(len(owners.get(sid, ())) > 1 for sid in present):
            kind = "wrong_merge"
        elif len(present) == len(members) and len(set(present)) == 1:
            kind = "correct"
        elif len(present) >= 2 and len(set(present)) == 1:
            kind = "partial"
        elif any(present.count(sid) >= 2 for sid in present):
            kind = "partial"  # some chapters share an ID, others have their own
        else:
            kind = "missed"
        link_rows.append((person, members, kind))
    return rows, link_rows


def rerun(folder):
    """Copy FOLDER's screenplays, rerun naming and linking, and return the copy."""
    dest = tempfile.mkdtemp(prefix="score-cast-")
    for rel, path in chapter_files(folder).items():
        target = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy(path, target)
    by_folder = {}
    for rel in chapter_files(dest):
        by_folder.setdefault(os.path.dirname(os.path.dirname(rel)), []).append(rel)
    for series, names in by_folder.items():
        root = os.path.join(dest, series)
        for name in names:
            path = os.path.join(dest, name)
            with open(path) as f:
                summary = json.load(f)
            raw = summary.get("raw_cast") or summary.get("cast") or {}
            pages = screenplay.infer_name_evidence(summary.get("pages") or [])
            assigned, _report = screenplay.resolve_names(pages)
            synopsis = ((summary.get("index") or {}).get("synopsis") or "")
            assigned, _notes = screenplay.align_synopsis(assigned, raw, synopsis)
            full = {}
            for cid, person in (raw or {}).items():
                if isinstance(person, dict):
                    # A name the new pass does not assign must not keep the old one.
                    full[cid] = dict(person, name=assigned.get(cid))
                    full[cid].pop("series_id", None)
            summary["raw_cast"] = json.loads(json.dumps(full))
            pages, reader = screenplay.display_names(summary.get("pages") or [], full)
            summary["pages"] = pages
            summary["cast"] = reader
            series_cast.sidecar.write(path, json.dumps(summary))
        doc = series_cast.rebuild_from_screenplays(root, series_name=os.path.basename(series))
        by_id = {person["id"]: person for person in doc.get("characters") or []}
        for book in doc.get("books") or []:
            stem = os.path.splitext(os.path.basename(book.get("source") or ""))[0]
            screenplay_path = next((os.path.join(dest, name) for name in names
                                    if stem and stem in os.path.basename(name)), None)
            if not screenplay_path:
                continue
            with open(screenplay_path) as f:
                summary = json.load(f)
            for cid, sid in (book.get("linked") or {}).items():
                for key in ("cast", "raw_cast"):
                    person = (summary.get(key) or {}).get(cid)
                    if isinstance(person, dict):
                        person["series_id"] = sid
                        if not person.get("name") and (by_id.get(sid) or {}).get("name"):
                            person["name"] = by_id[sid]["name"]
            series_cast.sidecar.write(screenplay_path, json.dumps(summary))
    return dest


def report(rows, links):
    counts = {}
    for row in rows:
        counts[row[-1]] = counts.get(row[-1], 0) + 1
        if row[-1] != "correct":
            print(f"name {row[-1]}: {row[0]} {row[1]} want {row[2]!r} got {row[3]!r}")
    print("names", counts)
    link_counts = {}
    for person, _members, kind in links:
        link_counts[kind] = link_counts.get(kind, 0) + 1
        if kind != "correct":
            print(f"link {kind}: {person}")
    print("links", link_counts)
    if link_counts.get("wrong_merge"):
        print("wrong merges are worse than missed links")


def main(argv):
    if len(argv) < 3:
        raise SystemExit("usage: score_cast.py FOLDER EXPECTED.json [--rerun]")
    folder = argv[1]
    if "--rerun" in argv:
        folder = rerun(folder)
    try:
        report(*score(folder, argv[2]))
    finally:
        if folder != argv[1]:
            shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    main(sys.argv)
