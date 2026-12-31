"""build-cbz-summary: a CBZ comic or manga into a searchable screenplay with a plot summary.

  build-cbz-summary -i BOOK.cbz [-o BOOK.md] [--cast CAST.md] [--summary SUMMARY.md] [--json BOOK.json]

Steps:
  1. Magiv3 (magi.py, on the CPU or a GPU: --device) finds the people, text regions and their text on every page.
  2. A vision LLM (screenplay.py, an OpenAI-style chat API) reads the pages two at a time,
     with those marks drawn on, and writes each panel: setting, what happens, every line of
     dialogue with its speaker, sound effects, and evidence for character names.
  3. Character names are settled by a vote over all the evidence; split IDs are merged.
  4. A text-only pass writes the story summary: synopsis, cast, scene-by-scene plot,
     chapters, themes and keywords.

Outputs: -o is the screenplay with the summary at its end (default: BOOK.md beside the
book). --cast, --summary and --json write extra files: the cast list, the summary alone,
and everything as one JSON document (pages, cast, summary) for search indexing.

--write-comicinfo also puts the results into the book's own ComicInfo.xml, where readers such
as Kavita show them: the synopsis and cast after the existing Summary (which is kept), the
named characters in Characters, and a provenance line in Notes (see comicinfo.py).
It also adds AI Summary to Tags when a complete, successful summary is written. With
--magi-only, --write-comicinfo instead adds Magiv after every page has been analyzed.
--comicinfo-only does just that from an earlier run, without the model; --dry-run shows the
changes and writes nothing.

Tags come from a fixed vocabulary (a JSON file, see tags.py; [tags] vocabulary in the config
or --vocabulary). --suggest-tags asks the model which of its tags the book shows, and which of
the book's own tags its pages plainly contradict, and prints what would change. --write-tags
also writes the result into Tags and Genre: existing values spelled another way become the
vocabulary's name, values on its remove list go, tags found "certain" (or "likely", with
--tags-min-confidence likely) are added with everything they imply, and values the
vocabulary does not know are kept. --remove-tags (implies --write-tags) also removes the
contradicted tags. The model's answer is kept in WORK/tags.json and reused while the
vocabulary and summary are unchanged (--retag asks again).

On shared machines (see guard.py): --share free-slot waits before each request until the
model server has room for this model without evicting another; --wait-for-renders URL waits
while a ComfyUI on the model server's GPU renders; --min-free-memory GiB stops
the run (exit 75, resumable) when this machine runs low.

--content-check asks the config's [check] prompt about the finished summary. A positive or
uncertain answer flags the book for review, retains the summary and exits with code 3.
With ComicInfo or tag writing enabled it adds Flagged, or removes it after a clean recheck.
Read-only and --dry-run invocations do not change the tag; ordinary tag inference cannot change it.
--mark-flagged adds the marker for a previously flagged book without rerunning the check.

Work files (Magi's output, pages read so far, the model's answers) go in a work folder
(default ~/.cache/build-cbz-summary/<book>-<hash of its pages>, so rewriting ComicInfo.xml or
moving the book keeps it), kept after the run unless --clean. A run that stops part way
resumes from there when started again; --fresh starts over. --summary-only rewrites just the
summary. manga-photo (pkgs/manga-photo) finds this folder from the book and reads magi.json
and the screenplay from it, so keep it (no --clean) for books you mean to render.
--discard-work removes just this book's work folder, leaving the book and sidecars alone.

--sidecars keeps the expensive output beside the book, where it travels with the library
(see sidecar.py): .magiv/BOOK.json (Magiv3's marks; reused instead of running the detector
while it is for the same pages and Magiv3 revision) and .screenplay/BOOK.json (pages, cast,
summary, tag answers and content check; it restores a missing work folder, so --tags-only,
--comicinfo-only and --summary-only need no earlier run here) with a readable
.screenplay/BOOK.md (--no-sidecar-markdown skips it). --magi-only runs just the detector:
with --sidecars, a first pass over a library can do Magiv3 on a GPU and a second the model.
A book the content check flags loses its sidecar files. manga-photo reads them too.
--series-cast keeps a shared cast and plot-thread registry in .series-cast/ beside the
folder (see series_cast.py). After a chapter is read, its people are matched by name to the
earlier chapters in the same directory and get stable series IDs; doubtful matches are
listed there as conflicts. The model is not shown the earlier cast. Run the chapters in order.

Settings come from /etc/build-cbz-summary/config.toml, then
~/.config/build-cbz-summary/config.toml, then each --config FILE, then the flags:

  [llm]
  url = "http://127.0.0.1:13305/api/v1"   # OpenAI-style API
  model = "<vision model as /models lists it>"
  api_key_file = "/run/secrets/..."        # or env LEMONADE_API_KEY
  share = "always"                         # or "free-slot"
  min_free_memory_gib = 0                  # 0: no check
  [magi]
  repo = "ragavsachdeva/magiv3"
  revision = "<commit>"                    # the snapshot in hf_hub_cache
  hf_hub_cache = "/var/lib/.../hf/hub"     # loaded offline from here
  threads = 16
  sound_effects = "Whap, Creak, ..."       # example SFX words for the detector rules
  [tags]
  vocabulary = "/path/to/tag-vocabulary.json"
  chunk_chars = 60000                      # screenplay text per tagging call
  prompt_rules = ["...", ...]              # extra rule lines for the tagging prompt
  [check]
  content = false                          # same as --content-check
  prompt = "..."                           # the content check's question (required for it)
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import sys
import tomllib
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import comicinfo  # noqa: E402
import guard  # noqa: E402
import screenplay  # noqa: E402
import cast_links  # noqa: E402
import series_cast  # noqa: E402
import sidecar  # noqa: E402
import tags  # noqa: E402

VERSION = "0.12.2"

# Overridable so tests never read the host's config.
SYSTEM_CONFIG = os.environ.get("BUILD_CBZ_SUMMARY_SYSTEM_CONFIG", "/etc/build-cbz-summary/config.toml")


def load_config(extra):
    cfg = {"llm": {}, "magi": {}, "tags": {}, "check": {}}
    user = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                        "build-cbz-summary", "config.toml")
    for path in [SYSTEM_CONFIG, user] + list(extra):
        if not os.path.exists(path):
            if path in extra:
                raise SystemExit(f"config file not found: {path}")
            continue
        with open(path, "rb") as f:
            data = tomllib.load(f)
        for section in ("llm", "magi", "tags", "check"):
            cfg[section].update(data.get(section) or {})
    return cfg


# What each part of a sidecar was made with (see versions()). Raise a number only when the change
# would give other output for the same book: everything made with the old one is then made
# again. build_cbz_summary.test.py fails when a prompt changes and its number does not.
PAGES_VERSION = "2"     # reading the pages: prompts, names, merging IDs (screenplay.py, people.py)
SUMMARY_VERSION = "1"   # the story summary
CHECK_VERSION = "1"     # the content check, besides its question
TAGS_VERSION = "1"      # finding the tags, besides the vocabulary
NAMES_VERSION = "4"     # settling names from the whole directory (cast_volume.py, cast_links.py, cast_partners.py)


def versions(a, cfg):
    """{part: what it would be made with now}. A part depends only on what is listed for it, so an
    unrelated change (the tool's own version, another setting) makes nothing out of date."""
    llm, mag, chk, tag = (cfg.get(k) or {} for k in ("llm", "magi", "check", "tags"))
    model = a.model or llm.get("model")
    vocabulary = a.vocabulary or tag.get("vocabulary")
    vocab_sha = tags.load_vocab(vocabulary)["sha"] if vocabulary and os.path.exists(vocabulary) else None

    def made(*parts):
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:12]
    magiv = None if a.no_magi else made(sidecar.MAGIV_VERSION, mag.get("repo"), mag.get("revision"))
    pages = made(PAGES_VERSION, model, magiv, mag.get("sound_effects"), a.format, a.pages_per_call, a.no_merge)
    return {
        "magiv": magiv,
        "pages": pages,
        "summary": made(SUMMARY_VERSION, model, pages),
        "check": made(CHECK_VERSION, a.check_model or chk.get("model") or model, chk.get("prompt")),
        "tags": made(TAGS_VERSION, model, vocab_sha, tag.get("prompt_rules"), a.tags_min_confidence, a.remove_tags),
        "names": made(NAMES_VERSION, model),
    }


def out_of_date(a, cfg, work):
    """--refresh: how to bring this book's saved output up to date, and the work folder set for it.
      "pages"    the pages were read with something older: read them again (folder emptied)
      "summary"  only the story summary was (folder to be filled from the sidecar)
      "saved"    neither: go on from the sidecar (the same); the check and the tags compare
                 for themselves what they were made with
      None       nothing saved yet, or a run that stopped halfway: go on with the work folder"""
    want = versions(a, cfg)
    doc = sidecar.load(sidecar.paths(a.input)["screenplay"], sidecar.SCREENPLAY_FORMAT, a.book_key)
    begun = os.path.exists(os.path.join(work, "pages.raw.jsonl"))
    have = (doc or {}).get("made_with") or {}
    if doc and have.get("pages") == want["pages"]:
        how = "saved" if have.get("summary") == want["summary"] else "summary"
    elif not doc and not begun or (_cached(work, "made_with.json") or {}).get("pages") == want["pages"]:
        return None
    else:
        how = "pages"
    if os.path.isdir(work):
        shutil.rmtree(work)
    os.makedirs(work)
    return how


def book_key(cbz):
    """A key for the book's pages: their names, sizes and CRCs from the zip index (no image
    is read). Rewriting ComicInfo.xml, touching or moving the file keeps it. manga-photo
    computes the same key (pkgs/manga-photo: summary_work_folder); keep the two in step."""
    with zipfile.ZipFile(cbz) as zf:
        parts = [f"{n}|{zf.getinfo(n).file_size}|{zf.getinfo(n).CRC}" for n in screenplay.list_pages(zf)]
    return hashlib.sha1("\n".join(parts).encode()).hexdigest()[:10]


def default_work(cbz):
    key = book_key(cbz)
    stem = os.path.splitext(os.path.basename(cbz))[0]
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "build-cbz-summary", f"{stem}-{key}")


def parse_args(argv):
    ap = argparse.ArgumentParser(prog="build-cbz-summary", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="See the top of build_cbz_summary.py for the config file format.")
    io_ = ap.add_argument_group("input and output")
    io_.add_argument("-i", "--input", help="the CBZ to read")
    io_.add_argument("-o", "--output", help="screenplay + summary, Markdown (default: the book's name with .md)")
    io_.add_argument("--cast", help="also write the cast list (Markdown) here")
    io_.add_argument("--summary", help="also write the story summary alone (Markdown) here")
    io_.add_argument("--json", help="also write pages, cast and summary as one JSON document here")
    io_.add_argument("--sidecars", action="store_true",
                     help="keep Magiv3's output and the finished screenplay beside the book, in .magiv/ and "
                          ".screenplay/, and reuse them (see sidecar.py)")
    io_.add_argument("--no-sidecar-markdown", action="store_true",
                     help="with --sidecars, skip the readable .screenplay/BOOK.md")
    io_.add_argument("--refresh", action="store_true",
                     help="with --sidecars: make again whatever part of the saved output was made with an older "
                          "version, model, question or vocabulary than now, and only that")
    io_.add_argument("--versions", action="store_true",
                     help="print what each part would be made with now, as JSON, and exit")
    io_.add_argument("--record-input", action="append", default=[], metavar="NAME=VALUE",
                     help="note in the sidecar where the settings came from (a commit); it makes nothing out of date")
    io_.add_argument("--series-cast", action="store_true",
                     help="link this book's cast by name to the earlier chapters in its directory "
                          "(.series-cast/), and add the finished chapter there")
    io_.add_argument("--series-cast-rebuild", metavar="FOLDER",
                     help="build .series-cast/ from FOLDER's existing .screenplay files and exit")
    io_.add_argument("--series-cast-second-pass", metavar="FOLDER",
                     help="with FOLDER's chapters read, record what each person is called and by whom, "
                          "look again for the people still without a name (text only, see "
                          "cast_links.py) and exit")
    io_.add_argument("--series-cast-repair", metavar="FOLDER",
                     help="print name changes for FOLDER's .screenplay files and exit (writes nothing)")
    io_.add_argument("--series-cast-repair-write", action="store_true",
                     help="with --series-cast-repair, write those changes (dry-run is the default)")
    io_.add_argument("--series-cast-compare", metavar="FOLDER",
                     help="print crop-comparison pairs for FOLDER and exit; does not write links")
    io_.add_argument("--work", help="work folder (default: ~/.cache/build-cbz-summary/<book>-<hash>)")
    io_.add_argument("--fresh", action="store_true", help="discard earlier work for this book and start over")
    io_.add_argument("--discard-work", action="store_true",
                     help="delete this book's work folder and exit; leave its sidecars and CBZ alone")
    io_.add_argument("--clean", action="store_true",
                     help="delete the work folder after a finished run (it is kept by default, for --summary-only)")

    ci = ap.add_argument_group("ComicInfo.xml")
    ci.add_argument("--write-comicinfo", action="store_true",
                    help="write synopsis, cast, characters and completion tag; with --magi-only, mark Magiv")
    ci.add_argument("--comicinfo-only", action="store_true",
                    help="only write ComicInfo.xml, from the work folder of a finished run (no model)")
    ci.add_argument("--dry-run", action="store_true", help="with the above: show the changes, write nothing")
    ci.add_argument("--mark-flagged", action="store_true",
                    help="add Flagged to ComicInfo.xml for a previously flagged book, then exit")

    tg = ap.add_argument_group("tags (from a fixed vocabulary)")
    tg.add_argument("--vocabulary", help="the tag vocabulary, JSON (default: [tags] vocabulary in the config)")
    tg.add_argument("--suggest-tags", action="store_true",
                    help="find the vocabulary's tags in the book and show what would change (writes WORK/tags.json)")
    tg.add_argument("--write-tags", action="store_true",
                    help="also write the tags into ComicInfo.xml: normalized, found tags added, implications added")
    tg.add_argument("--remove-tags", action="store_true",
                    help="also remove tags the pages plainly contradict (implies --write-tags)")
    tg.add_argument("--tags-min-confidence", choices=["certain", "likely"], default="certain",
                    help="add found tags at this confidence or above (default certain)")
    tg.add_argument("--tags-only", action="store_true",
                    help="only the tag pass, from the work folder of a finished run (shows; writes with --write-tags)")
    tg.add_argument("--retag", action="store_true", help="ask the model again even if WORK/tags.json still applies")

    run = ap.add_argument_group("what to run")
    run.add_argument("--summary-only", action="store_true",
                     help="rewrite only the story summary from the work folder of a finished run")
    run.add_argument("--no-summary", action="store_true", help="skip the story summary")
    run.add_argument("--limit", type=int, help="only the first N pages (quick tests)")
    run.add_argument("--no-merge", action="store_true", help="don't merge character IDs that look like one person")
    run.add_argument("--save-raw", action="store_true", help="keep the model's raw answers in WORK/raw/")
    run.add_argument("--save-marked", action="store_true", help="keep the marked page images in WORK/marked/")

    llm = ap.add_argument_group("vision model (defaults from the config)")
    llm.add_argument("--url", help="OpenAI-style API base URL")
    llm.add_argument("--model", help="model name, as the server's /models lists it")
    llm.add_argument("--key-file", help="file holding the API key (or env LEMONADE_API_KEY)")
    llm.add_argument("--format", choices=["compact", "json"], default="compact",
                     help="answer format asked of the model: compact (default, ~40%% faster) or json")
    llm.add_argument("--pages-per-call", type=int, default=2, help="pages per request (default 2)")
    llm.add_argument("--timeout", type=int, default=1800, help="seconds per request; allow for a model load")
    llm.add_argument("--thinking", choices=["low", "high", "xhigh"], help="turn on the model's thinking")

    magi = ap.add_argument_group("Magiv3 detector")
    magi.add_argument("--magi", help="use this Magiv3 output (JSON) instead of running the detector")
    magi.add_argument("--no-magi", action="store_true", help="read the pages unmarked (faster, less accurate)")
    magi.add_argument("--magi-only", action="store_true",
                      help="only run Magiv3 (with --sidecars: write .magiv/BOOK.json) and stop")
    magi.add_argument("--threads", type=int, help="CPU threads for the detector")
    magi.add_argument("--device", default="cpu",
                      help="where the detector runs: cpu (default), gpu (NVIDIA or AMD: torch calls both "
                           "cuda), or a torch device name")

    sh = ap.add_argument_group("shared machines")
    sh.add_argument("--share", choices=["always", "free-slot"],
                    help="free-slot: before each request, wait until the server can hold this model "
                         "without evicting another (default from [llm] share, else always)")
    sh.add_argument("--min-free-memory", type=float, metavar="GIB",
                    help="stop (exit 75, resumable) when this machine has less memory available")
    sh.add_argument("--wait-for-renders", metavar="URL",
                    help="before each request, wait while the ComfyUI at URL renders (one sharing the model server's GPU)")
    sh.add_argument("--content-check", action="store_true",
                    help="check the finished summary using [check] prompt; flag for review and exit 3 if positive or unsure")
    sh.add_argument("--check-model", help="model for the content check (default: [check] model, else the vision model)")

    ap.add_argument("--config", action="append", default=[], help="extra config file (TOML), may repeat")
    return ap.parse_args(argv)


def magi_covers(doc, cbz):
    """Whether a .magiv document has a record for each of the book's pages (made before page
    labels kept dots in names, it may have one record for the whole book)."""
    with zipfile.ZipFile(cbz) as zf:
        want = {screenplay.page_label(n) for n in screenplay.list_pages(zf)}
    return bool(want) and want <= {p.get("page") for p in sidecar.magi_pages(doc)}


def run_magi(a, cfg, work):
    """Path of the Magiv3 output for this book, running the detector if needed (None with --no-magi)."""
    if a.no_magi:
        return None
    if a.magi:
        return a.magi
    out = os.path.join(work, "magi.json")
    m = cfg["magi"]
    side = sidecar.paths(a.input)["magiv"]
    if a.sidecars and not a.fresh:
        doc = sidecar.load(side, sidecar.MAGIV_FORMAT, a.book_key, revision=m.get("revision"))
        if doc and doc.get("detection", "1") != sidecar.MAGIV_VERSION:
            doc = None
        if doc and not magi_covers(doc, a.input):
            print(f"magi: {side} does not cover every page; running the detector again", file=sys.stderr)
            doc = None
        if doc:
            with open(out, "w") as f:
                json.dump(doc["pages"], f)
            print(f"magi: using {side}", file=sys.stderr)
            return out
    # Always through detect: it keeps the pages already in magi.json and reads only missing
    # ones (a --limit run leaves some), loading the model only if there are any.
    if not (m.get("repo") and m.get("revision")):
        raise SystemExit("no Magiv3 model configured ([magi] repo and revision): set them, or use --no-magi")
    if m.get("hf_hub_cache"):
        os.environ["HF_HUB_CACHE"] = m["hf_hub_cache"]
    os.environ["HF_HUB_OFFLINE"] = "1"
    import magi
    try:
        magi.detect(a.input, out, m["repo"], m["revision"], threads=a.threads or int(m.get("threads", 16)),
                    device=a.device, limit=a.limit)
    except OSError as e:
        raise SystemExit(f"Magiv3 could not load {m['repo']}@{m['revision']} from "
                         f"{os.environ.get('HF_HUB_CACHE')}: {e}\n(or run with --no-magi)")
    if a.sidecars and not a.limit:
        with open(out) as f:
            pages = json.load(f)
        sidecar.write(side, json.dumps({"format": sidecar.MAGIV_FORMAT, "book_key": a.book_key,
                                        "repo": m["repo"], "revision": m["revision"],
                                        "detection": sidecar.MAGIV_VERSION, "tool": f"build-cbz-summary {VERSION}",
                                        "date": datetime.date.today().isoformat(), "pages": pages},
                                       ensure_ascii=False))
        print(f"wrote {side}", file=sys.stderr)
    return out


def screenplay_argv(a, cfg, work, magi_path):
    llm = cfg["llm"]
    url = a.url or llm.get("url")
    model = a.model or llm.get("model")
    if not (url and model):
        raise SystemExit("no vision model configured: set [llm] url and model, or pass --url and --model")
    argv = [a.input, "--out", work, "--url", url, "--model", model, "--format", a.format,
            "--pages-per-call", str(a.pages_per_call), "--timeout", str(a.timeout)]
    key_file = a.key_file or llm.get("api_key_file")
    if key_file and not os.environ.get("LEMONADE_API_KEY"):
        argv += ["--key-file", key_file]
    if magi_path:
        argv += ["--magi", magi_path]
    for flag in ("no_merge", "save_raw", "save_marked", "summary_only"):
        if getattr(a, flag):
            argv.append("--" + flag.replace("_", "-"))
    if a.no_summary:
        argv.append("--no-synopsis")
    if a.limit:
        argv += ["--limit", str(a.limit)]
    if a.thinking:
        argv += ["--thinking", a.thinking]
    if a.series_cast and not a.summary_only:
        path, _, _ = series_registry(a)
        if os.path.isfile(path):
            argv += ["--prior-cast", path]
    if not a.summary_only and os.path.exists(os.path.join(work, "pages.raw.jsonl")):
        argv.append("--resume")
    return argv


def series_registry(a):
    """(json path, key, display name) of the registry this book shares with its directory."""
    cached = getattr(a, "_series_registry", None)
    if cached:
        return cached
    key, display = series_cast.folder_key(a.input)
    a._series_registry = (series_cast.paths(a.input, key), key, display)
    return a._series_registry


def check_sha(question):
    return hashlib.sha1((question or "").strip().encode()).hexdigest()[:10]


def absorb_series_cast(a, cfg):
    """Bring this directory's finished chapters that the registry lacks into it, before this
    one is read: they may have been read before --series-cast was on. A flagged chapter stays
    out, and with the content check on so does one that has not passed the current check."""
    path, key, display = series_registry(a)
    checking = a.content_check or cfg["check"].get("content")
    want = check_sha(cfg["check"].get("prompt"))

    def accept(summary):
        found = summary.get("content_check") or {}
        return not found.get("flagged") and (not checking or found.get("question_sha") == want)

    folder = os.path.dirname(os.path.abspath(a.input))
    crop_dir = os.path.dirname(path)
    doc, added = series_cast.absorb_saved(
        series_cast.load(path) or series_cast.empty(display, key), folder, display,
        tool=f"build-cbz-summary {VERSION}", crop_dir=crop_dir, write_back=True,
        skip={os.path.basename(a.input)}, accept=accept)
    shutil.rmtree(os.path.join(crop_dir, ".rebuild-tmp"), ignore_errors=True)
    if added:
        series_cast.save(path, doc)
        print(f"series cast: added {added} chapter(s) read earlier", file=sys.stderr)


def second_pass(a, cfg):
    """--series-cast-second-pass: look again for the people a finished directory left unnamed."""
    folder = os.path.abspath(a.series_cast_second_pass)
    path = series_cast.paths(os.path.join(folder, "x.cbz"), series_cast.folder_key(os.path.join(folder, "x.cbz"))[0])
    doc = series_cast.load(path)
    if not doc:
        raise SystemExit(f"no {path}: read the chapters with --series-cast first")
    set_gate(a, cfg)
    args = llm_args(a, cfg)
    args.temperature = 0
    found, joined, changed, failed = cast_links.second_pass(
        folder, doc, json_caller(args, cast_links.SYSTEM), lambda messages, limit: screenplay.chat(args, messages, limit))
    series_cast.save(path, doc)
    print(f"second pass: {found} recovered name(s), {len(joined)} joined, {changed} screenplay(s) changed"
          + (f", {failed} chapter(s) not asked" if failed else ""),
          file=sys.stderr)


def in_series_cast(a):
    """Whether the registry has this chapter. An unchanged one is not added again: that would drop
    what the second pass recorded about it."""
    doc = series_cast.load(series_registry(a)[0]) or {}
    return any(b.get("source") == os.path.basename(a.input) for b in doc.get("books") or [])


def commit_series_cast(a, work, summary, named):
    """Merge this finished chapter into .series-cast/ and stamp series IDs onto its pages.

    A partial --limit run is not committed: it has not seen the whole chapter. The screenplay
    already applied names for people matched to earlier chapters; this adds IDs for people
    who are new in this chapter and records crops for the next one."""
    path, key, display = series_registry(a)
    fields = comicinfo.current(comicinfo.read(a.input))
    doc = series_cast.load(path) or series_cast.empty(display, key)
    blob = {}
    link_path = os.path.join(work, "series_links.json")
    had_record = os.path.isfile(link_path)
    if had_record:
        with open(link_path) as f:
            blob = json.load(f)
    raw = summary.get("raw_cast") or summary.get("cast") or {}
    chapter_cast = {}
    for cid, person in raw.items():
        chapter_cast[cid] = dict(person)
        named_person = (summary.get("cast") or {}).get(cid) or {}
        if named_person.get("name"):
            chapter_cast[cid]["name"] = named_person["name"]
        elif person.get("name"):
            chapter_cast[cid]["name"] = person["name"]
        if person.get("name_from"):
            chapter_cast[cid]["name"] = None  # the second pass found it: not printed evidence
    lines = screenplay.line_counts(named)
    synopsis = ((summary.get("index") or {}).get("synopsis") or "").strip()
    source = os.path.basename(a.input)
    if had_record:
        links_in = dict(blob.get("links") or {})
        for row in blob.get("conflicts") or []:
            if str(row.get("reason") or "").startswith("review:") and row.get("chapter_id") in chapter_cast:
                chapter_cast[row["chapter_id"]] = dict(chapter_cast[row["chapter_id"]], name=None)
                links_in.pop(row["chapter_id"], None)
    else:
        # A restored work folder has no series_links.json. Reuse the IDs already stored
        # rather than minting a second person for the same chapter.
        links_in = {}
        for book in doc.get("books") or []:
            if book.get("source") == source:
                links_in = dict(book.get("linked") or {})
        for cid, person in chapter_cast.items():
            if person.get("series_id") and cid not in links_in:
                links_in[cid] = person["series_id"]
        known = {p["id"] for p in doc.get("characters") or []}
        links_in = {cid: sid for cid, sid in links_in.items() if sid in known}
        if not links_in:
            # Read before the registry existed: match it now, as absorb_saved would.
            matched, _, links_in, _, _, conflicts = series_cast.match_saved(
                doc, os.path.dirname(os.path.abspath(a.input)), dict(summary, pages=named), source, display,
                series_cast.author_key(fields))
            for cid, person in matched.items():
                if cid in chapter_cast and not person.get("name"):
                    chapter_cast[cid]["name"] = None
            blob["conflicts"] = conflicts
    doc["conflicts"] = ([c for c in doc.get("conflicts") or [] if c.get("source") != source]
                        + [dict(c, source=source) for c in blob.get("conflicts") or []])
    crop_files = {cid: [os.path.join(work, rel) for rel in rels]
                  for cid, rels in (blob.get("crops") or {}).items()}
    doc, links = series_cast.update(
        doc, chapter_cast, lines=lines, source=source,
        links=links_in, plot=synopsis, crop_sigs=blob.get("sigs"),
        crop_files=crop_files, crop_dir=os.path.dirname(path), tool=f"build-cbz-summary {VERSION}",
        evidence=blob.get("evidence"), series_name=display, carry_plot=series_cast.is_manga(fields),
        author=series_cast.author_key(fields))
    series_cast.save(path, doc)
    filled = series_cast.backfill_saved(os.path.dirname(os.path.abspath(a.input)), doc)
    if filled:
        print(f"series cast: named that person in {filled} earlier screenplay(s)", file=sys.stderr)
    named = series_cast.stamp_pages(named, links)
    cast = summary.get("cast") or {}
    by_id = {p["id"]: p for p in doc.get("characters") or []}
    for cid, person in cast.items():
        sid = links.get(cid)
        if not sid:
            continue
        person["series_id"] = sid
        known = by_id.get(sid) or {}
        if known.get("name") and not person.get("name"):
            person["name"] = known["name"]
        raw_person = (summary.get("raw_cast") or {}).get(cid)
        if isinstance(raw_person, dict):
            raw_person["series_id"] = sid
            if person.get("name") and not raw_person.get("name"):
                raw_person["name"] = person["name"]
    with open(os.path.join(work, "pages.jsonl"), "w") as f:
        for page in named:
            f.write(json.dumps(page, ensure_ascii=False) + "\n")
    json.dump(summary, open(os.path.join(work, "summary.json"), "w"), indent=2, ensure_ascii=False)
    if not summary.get("index_error"):
        with open(os.path.join(work, "screenplay.md"), "w") as f:
            f.write(screenplay.markdown(named, summary))
    print(f"series cast: {path} ({len(doc.get('characters') or [])} people, "
          f"{len(doc.get('threads') or [])} plot threads)", file=sys.stderr)
    return named, summary


def cast_markdown(summary, named):
    cast = screenplay.named_cast(summary.get("cast") or {})
    lines = screenplay.line_counts(named)
    order = sorted(cast, key=lambda cid: (not cast[cid].get("name"), -lines.get(cid, 0)))
    out = [f"# Cast: {summary.get('source', '')}\n"]
    for cid in order:
        c = cast[cid]
        label = c.get("name") or f"Unnamed ({cid})"
        out.append(f"- **{label}** ({lines.get(cid, 0)} lines)")
        for k in ("role", "look"):
            if c.get(k):
                out.append(f"  - {k}: {c[k]}")
    return "\n".join(out) + "\n"


def summary_markdown(summary, named):
    index = summary.get("index")
    if not index:
        return None
    body = screenplay.render_summary(index, screenplay.named_cast(summary.get("cast") or {}),
                                     screenplay.line_counts(named))
    body = body.replace("\n---\n", "", 1).replace("## Story summary\n", f"# {summary.get('source', '')}\n", 1)
    return body.lstrip("\n")


def write(path, text):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    print(f"wrote {path}", file=sys.stderr)


TAG_SYSTEM = """You tag manga from machine-made screenplays, using only a given list of tags.
You reply with JSON only, never with advice or questions."""


def llm_args(a, cfg):
    llm = cfg["llm"]
    url, model = a.url or llm.get("url"), a.model or llm.get("model")
    if not (url and model):
        raise SystemExit("no vision model configured: set [llm] url and model, or pass --url and --model")
    key_file = a.key_file or llm.get("api_key_file")
    key = os.environ.get("LEMONADE_API_KEY") or (open(key_file).read().strip() if key_file else "")
    return argparse.Namespace(url=url, model=model, key=key, temperature=0.2, json_mode=False,
                              thinking=a.thinking, thinking_budget=16000, timeout=a.timeout)


def json_caller(args, system=TAG_SYSTEM):
    import time
    import urllib.error

    def call(prompt, what):
        ask = args
        for attempt in range(3):
            try:
                out, _, _ = screenplay.chat(ask, [{"role": "system", "content": system},
                                                   {"role": "user", "content": prompt}], 6000)
                return screenplay.parse_json(out)
            except (ValueError, KeyError) as e:
                print(f"  bad JSON in {what} (try {attempt + 1}): {e}", file=sys.stderr)
                # At temperature 0 the same request gives the same bad answer: vary the retries.
                ask = argparse.Namespace(**dict(vars(args), temperature=max(args.temperature, 0.3)))
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                print(f"  {what} request failed (try {attempt + 1}): {e!r}", file=sys.stderr)
                time.sleep(60 * (attempt + 1))
        raise SystemExit(f"{what} failed")
    return call


CHECK_SYSTEM = """You check machine-made manga summaries for one question and reply with JSON only."""


def text_sha(summary, named=()):
    """A fingerprint of the text the content check (and, with the pages, the tags) judge. Names and
    series IDs are left out: linking chapters adds them later, and the answer would be the same."""
    cast = summary.get("raw_cast") or summary.get("cast") or {}
    text = [summary.get("index"), {i: [c.get("look"), c.get("role")] for i, c in cast.items()},
            [[p.get("page"), [[pan.get("setting"), pan.get("description"), pan.get("sfx"),
                               [d.get("text") for d in pan.get("dialogue") or []]]
                              for pan in p.get("panels") or []]] for p in named]]
    return hashlib.sha256(json.dumps(text, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]


def set_flagged(cbz, flagged, dry_run=False):
    old = comicinfo.read(cbz)
    xml, changes = (comicinfo.add_tags if flagged else comicinfo.remove_tags)(old, ["Flagged"])
    if changes and not dry_run:
        comicinfo.replace_xml(cbz, xml)
    if changes:
        print(f"ComicInfo.xml: {'would ' if dry_run else ''}{'add' if flagged else 'remove'} Flagged", file=sys.stderr)
    return changes


def writes_info(a):
    return not a.limit and (a.write_comicinfo or a.comicinfo_only or a.write_tags or a.remove_tags)


def set_gate(a, cfg):
    """The guard for every model request; returns it (or None without a model configured)."""
    llm = cfg["llm"]
    url, model = a.url or llm.get("url"), a.model or llm.get("model")
    share = a.share or llm.get("share") or "always"
    min_free = a.min_free_memory if a.min_free_memory is not None else float(llm.get("min_free_memory_gib") or 0)
    screenplay.BEFORE_REQUEST = None
    if not (url and model):
        return None
    gate = guard.Gate(url, model, llm_args(a, cfg).key, share=share, min_free_gib=min_free,
                      renders=a.wait_for_renders)
    screenplay.BEFORE_REQUEST = gate
    return gate


MAX_FRONT_MATTER = 20   # pages; a longer book without a story was summarized badly


def no_story(summary, named):
    """True for a short book whose pages were all read and which has no scene to tell: often the "first
    chapter" of a volume, with only its cover, color pages and contents."""
    index = summary.get("index") or {}
    return bool(index and not summary.get("index_error") and not index.get("scenes") and not index.get("synopsis")
                and 0 < len(named) <= MAX_FRONT_MATTER and not any(p.get("error") for p in named))


def check_content(a, cfg, work, summary, pages=()):
    """Run the content check (cached in WORK/content-check.json). pages: see guard.content_check."""
    sha = text_sha(summary, pages)
    path = os.path.join(work, "content-check.json")
    result = None
    if os.path.exists(path):
        with open(path) as f:
            result = json.load(f)
    question = cfg["check"].get("prompt") or ""
    if not question.strip():
        raise SystemExit("the content check needs [check] prompt in the config; refusing to skip it")
    args = llm_args(a, cfg)
    # The check may use its own model ([check] model): one that judges strictly, not the one
    # that wrote the summary. A change of model or question runs the check again.
    args.model = a.check_model or cfg["check"].get("model") or args.model
    # The same summary gets the same verdict: no sampling (it passed a book twice, then flagged it).
    args.temperature = 0
    question_sha = check_sha(question)
    if not result or "verdict" not in result or (result.get("summary_sha"), result.get("model"), result.get("question_sha")) != (
            sha, args.model, question_sha):
        gate, model = screenplay.BEFORE_REQUEST, None
        if gate is not None:
            model, gate.model = gate.model, args.model
        try:
            result = guard.content_check(
                summary, screenplay.cast_line(screenplay.named_cast(summary.get("cast") or {})),
                json_caller(args, CHECK_SYSTEM), question, pages)
        finally:
            if gate is not None:
                gate.model = model
        result.update(summary_sha=sha, model=args.model, question_sha=question_sha,
                      date=datetime.date.today().isoformat())
        with open(path, "w") as f:
            json.dump(result, f, indent=1)
    if result["flagged"]:
        print(f"content check: FLAGGED ({result['verdict']}): {result['reason']} pp. {result['pages']}",
              file=sys.stderr)
    else:
        print("content check: ok", file=sys.stderr)
    return result


def run_tags(a, cfg, work, summary, named):
    """(plan, found): the tags the model finds (cached in WORK/tags.json) and the new values."""
    path = a.vocabulary or cfg["tags"].get("vocabulary")
    if not path:
        raise SystemExit("no tag vocabulary: set [tags] vocabulary in the config, or pass --vocabulary")
    try:
        vocab = tags.load_vocab(path)
    except (OSError, tags.VocabularyError) as e:
        raise SystemExit(f"tag vocabulary: {e}")
    # Pipeline markers are recorded by their respective steps, not inferred by the tag pass.
    markers = {name for name in vocab["tags"] if tags.key(name) in {"magiv", "ai summary", "flagged"}}
    for name, spec in vocab["tags"].items():
        if name in markers:
            spec.update(suggest=False, removable=False, add=False)
        spec["implies"] = [t for t in spec["implies"] if t not in markers]
    fields = {f: tags.split_values(comicinfo.current(comicinfo.read(a.input)).get(f)) for f in tags.FIELDS}
    existing = tags.normalize(vocab, fields)["canonical"]
    summary_sha = text_sha(summary, named)
    cache = os.path.join(work, "tags.json")
    cached = None
    if os.path.exists(cache) and not a.retag:
        with open(cache) as f:
            cached = json.load(f)
    made = versions(a, cfg)["tags"]
    if a.refresh and cached and cached.get("made_with") != made:
        cached = None  # the vocabulary and the summary are compared below; this is the rest
    if tags.reusable(cached, vocab, summary_sha, existing):
        found = cached
        print("tags: reusing the model's earlier answer (WORK/tags.json)", file=sys.stderr)
    else:
        args = llm_args(a, cfg)
        index = summary.get("index") or {}
        found = tags.find(vocab, existing, index.get("synopsis"),
                          screenplay.cast_line(screenplay.named_cast(summary.get("cast") or {})), named,
                          screenplay.render, json_caller(args),
                          chunk_chars=int(cfg["tags"].get("chunk_chars", tags.CHUNK_CHARS)),
                          rules=cfg["tags"].get("prompt_rules") or ())
        found.update(vocabulary=path, vocabulary_version=vocab["version"], vocabulary_sha=vocab["sha"],
                     summary_sha=summary_sha, model=args.model, made_with=made,
                     date=datetime.date.today().isoformat())
        with open(cache, "w") as f:
            json.dump(found, f, indent=1, ensure_ascii=False)
    detected = tags.detect(vocab, page_sizes(a.input))
    if detected:
        found = dict(found, present={**(found.get("present") or {}), **detected})
    change = tags.plan(vocab, fields, found, a.tags_min_confidence, remove_contradicted=a.remove_tags)
    change["vocabulary_version"] = vocab["version"]
    change["before"] = fields
    verb = "would" if (a.dry_run or not a.write_tags) else "will"
    for line in tags.report(change, found, verb) or ["tags: nothing to change"]:
        print(f"tags: {line}", file=sys.stderr)
    return change, found


def page_sizes(cbz):
    """[(label, width, height)] of the book's pages, from the image headers only."""
    from PIL import Image
    out = []
    with zipfile.ZipFile(cbz) as zf:
        for name in screenplay.list_pages(zf):
            try:
                with zf.open(name) as f, Image.open(f) as im:
                    out.append((screenplay.page_label(name), *im.size))
            except (OSError, ValueError):
                continue
    return out


def tag_note(old_note, change):
    """The tags part of the Notes line: what this tool has added and removed, over all runs."""
    m = re.search(r"\| tags vocab \S+: added (.*?); removed (.*)$", old_note or "")
    prev_added = [t for t in tags.split_values(m.group(1)) if t != "-"] if m else []
    prev_removed = [t for t in tags.split_values(m.group(2)) if t != "-"] if m else []
    final = set(change["tags"])
    added = [t for t in dict.fromkeys(prev_added + change["added"] + change["implied"]) if t in final]
    removed = [t for t in dict.fromkeys(prev_removed + change["removed"] + change["dropped"]) if t not in final]
    return (f"| tags vocab {change['vocabulary_version']}: added {', '.join(added) or '-'}; "
            f"removed {', '.join(removed) or '-'}")


def update_comicinfo(a, cfg, summary, named, change=None):
    """Write the summary (summary None: leave it) and, with change, the planned Tags and Genre."""
    model = a.model or cfg["llm"].get("model") or "?"
    note = f"v{VERSION} {datetime.date.today().isoformat()} model={model}"
    old_note = comicinfo.note_of(comicinfo.read(a.input))
    if change is not None:
        note += " " + tag_note(old_note, change)
    elif "| tags " in old_note:
        note += " " + old_note[old_note.index("| tags "):]
    with zipfile.ZipFile(a.input) as zf:
        pages = {screenplay.page_label(n) for n in screenplay.list_pages(zf)}
    complete = (pages and pages == {str(p.get("page")) for p in named}
                and not any(p.get("error") for p in named))
    completion = []
    if summary and not a.limit and a.sidecars and not a.no_magi:
        magiv = sidecar.load(sidecar.paths(a.input)["magiv"], sidecar.MAGIV_FORMAT, a.book_key,
                             revision=cfg["magi"].get("revision"))
        if magiv and magi_covers(magiv, a.input):
            completion.append("Magiv")
    if complete and summary and not a.limit and not summary.get("index_error") \
            and (summary.get("index") or {}).get("synopsis"):
        completion.append("AI Summary")
    changes = comicinfo.write(a.input, summary, named, note, dry_run=a.dry_run,
                              tags=change["fields"] if change is not None else None,
                              completion_tags=completion)
    verb = "would change" if a.dry_run else "changed"
    if not changes:
        print("ComicInfo.xml: already up to date", file=sys.stderr)
    for field, (old, new) in changes.items():
        print(f"ComicInfo.xml {verb} {field}:\n  - {old!r}\n  + {new!r}", file=sys.stderr)


def _cached(work, name):
    path = os.path.join(work, name)
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return None


def restore_screenplay(a, work):
    """Rebuild the work folder from the book's .screenplay file (when the cache is gone), byte for
    byte, so the cached tag answers and content check in it still apply. True if it did."""
    path = sidecar.paths(a.input)["screenplay"]
    doc = sidecar.load(path, sidecar.SCREENPLAY_FORMAT, a.book_key)
    if not doc:
        return False
    summary = {k: v for k, v in doc.items()
               if k != "pages" and (k == "raw_cast" or k not in sidecar.SCREENPLAY_META)}
    # raw_cast stays where the sidecar had it, so summary.json matches the run that wrote it.
    summary["raw_cast"] = doc.get("raw_cast") or doc.get("cast") or {}
    summary["cast"] = screenplay.display_names([], summary["raw_cast"])[1]
    named = doc["pages"]
    with open(os.path.join(work, "pages.jsonl"), "w") as f:
        for p in named:
            f.write(json.dumps(p, ensure_ascii=False) + "\n")
    with open(os.path.join(work, "summary.json"), "w") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)
    with open(os.path.join(work, "screenplay.md"), "w") as f:
        f.write(screenplay.markdown(named, summary))
    for name, key in (("content-check.json", "content_check"), ("tags.json", "tag_answers"),
                      ("made_with.json", "made_with")):
        if doc.get(key):
            with open(os.path.join(work, name), "w") as f:
                json.dump(doc[key], f, indent=1)
    print(f"restored the work folder from {path}", file=sys.stderr)
    return True


def likely_tags_markdown(tag_answers, added):
    """A section listing the tags the model found only "likely" and that the book did not get
    (ComicInfo.xml takes only certain ones, unless --tags-min-confidence likely), each marked
    as only likely, with its pages and evidence; "" when there are none."""
    found = (tag_answers or {}).get("present") or {}
    rows = [(t, f) for t, f in sorted(found.items()) if f.get("confidence") == "likely" and t not in added]
    if not rows:
        return ""
    lines = ["", "## Tags found only likely", "",
             "Not added to ComicInfo.xml: the model found these only likely, not certain.", ""]
    for t, f in rows:
        lines.append(f"- {t} (only likely; {f.get('pages') or 'no pages given'}): {f.get('evidence') or ''}".rstrip())
    return "\n".join(lines) + "\n"


def made_with(a, cfg, work):
    """What the saved parts were made with: the pages and summary as recorded when they were made
    (nothing for ones from before this was kept), the check and the tags as they are now."""
    now, out = versions(a, cfg), dict(_cached(work, "made_with.json") or {})
    if a.content_check or (cfg.get("check") or {}).get("content"):
        out["check"] = now["check"]
    if a.suggest_tags or a.write_tags or a.tags_only:
        out["tags"] = now["tags"]
    if a.record_input:
        out["inputs"] = dict(x.split("=", 1) for x in a.record_input if "=" in x)
    return out


def save_screenplay(a, cfg, work, summary, named, read_pages, change=None):
    """Write .screenplay/BOOK.json (the --json document plus what made it and the cached
    answers) and, unless --no-sidecar-markdown, .screenplay/BOOK.md: the screenplay with its
    summary, then the tags found only likely (not added)."""
    p = sidecar.paths(a.input)
    if read_pages:
        magiv = None if a.no_magi else {"revision": None if a.magi else cfg["magi"].get("revision"),
                                        "file": a.magi or os.path.relpath(p["magiv"], os.path.dirname(p["screenplay"]))}
    else:
        old = sidecar.load(p["screenplay"], sidecar.SCREENPLAY_FORMAT, a.book_key)
        magiv = old.get("magiv") if old else None
    doc = dict(summary, cast=screenplay.named_cast(summary.get("cast") or {}), pages=named)
    doc.update(author=series_cast.author_key(comicinfo.current(comicinfo.read(a.input))),
               format=sidecar.SCREENPLAY_FORMAT, book_key=a.book_key, tool=f"build-cbz-summary {VERSION}",
               date=datetime.date.today().isoformat(), magiv=magiv,
               raw_cast=summary.get("raw_cast") or summary.get("cast") or {},
               content_check=_cached(work, "content-check.json"), tag_answers=_cached(work, "tags.json"),
               made_with=made_with(a, cfg, work))
    sidecar.write(p["screenplay"], json.dumps(doc, indent=1, ensure_ascii=False))
    if a.no_sidecar_markdown:
        if os.path.exists(p["markdown"]):
            os.remove(p["markdown"])
    else:
        added = set((change or {}).get("tags") or [])
        with open(os.path.join(work, "screenplay.md")) as f:
            sidecar.write(p["markdown"], f.read() + likely_tags_markdown(doc["tag_answers"], added))
    print(f"wrote {p['screenplay']}", file=sys.stderr)


def main(argv=None):
    a = parse_args(argv)
    if a.series_cast_repair:
        folder = os.path.join(a.series_cast_repair, sidecar.SCREENPLAY_DIR)
        if not os.path.isdir(folder):
            raise SystemExit(f"no {folder}")
        for name in sorted(n for n in os.listdir(folder) if n.endswith(".json")):
            changed = series_cast.repair_screenplay(
                os.path.join(folder, name), write=a.series_cast_repair_write)
            print(f"{name}: {changed or 'unchanged'}", file=sys.stderr)
        if not a.series_cast_repair_write:
            print("dry-run: nothing written (pass --series-cast-repair-write to write)", file=sys.stderr)
        return
    if a.series_cast_compare:
        series_cast.print_comparisons(a.series_cast_compare, url=a.url, model=a.model, key_file=a.key_file)
        return
    if a.series_cast_rebuild:
        doc = series_cast.rebuild_from_screenplays(
            a.series_cast_rebuild, tool=f"build-cbz-summary {VERSION}", accept=series_cast.not_flagged)
        path = series_cast.paths(os.path.join(a.series_cast_rebuild, "x.cbz"), doc["key"])
        series_cast.save(path, doc)
        print(f"series cast: {path} ({len(doc.get('characters') or [])} people)", file=sys.stderr)
        return
    if a.series_cast_second_pass:
        second_pass(a, load_config(a.config))
        return
    if a.versions:
        print(json.dumps(versions(a, load_config(a.config))))
        return
    if not a.input:
        raise SystemExit(f"not a file: {a.input}")
    if a.mark_flagged:
        set_flagged(a.input, True, a.dry_run)
        return
    work = a.work or default_work(a.input)
    if a.discard_work:
        if os.path.isdir(work):
            shutil.rmtree(work)
        print(f"discarded work folder: {work}", file=sys.stderr)
        return
    cfg = load_config(a.config)
    gate = set_gate(a, cfg)
    if a.fresh and os.path.isdir(work):
        shutil.rmtree(work)
    os.makedirs(work, exist_ok=True)
    print(f"work folder: {work}", file=sys.stderr)
    a.book_key = book_key(a.input) if a.sidecars else None
    stale = (out_of_date(a, cfg, work) if a.refresh and a.sidecars and not a.fresh and not a.limit
             and not (a.magi_only or a.summary_only or a.comicinfo_only or a.tags_only) else None)
    if stale:
        print("refresh: " + {"pages": "reading the pages again, they were read with something older",
                             "summary": "writing the story summary again, it was made with something older",
                             "saved": "the pages and the summary are up to date"}[stale], file=sys.stderr)
    restored = (stale != "pages" and a.sidecars and not a.fresh and not a.magi_only
                and not os.path.exists(os.path.join(work, "summary.json")) and restore_screenplay(a, work))

    for flag in ("summary_only", "comicinfo_only", "tags_only"):
        if getattr(a, flag) and not os.path.exists(os.path.join(work, "summary.json")):
            raise SystemExit(f"--{flag.replace('_', '-')} needs a finished run in {work}")
    if stale == "summary":
        a.summary_only = True  # the pages stay as they are
    if a.magi_only:
        if gate:
            gate.check_memory()
        magi_path = run_magi(a, cfg, work)
        if a.write_comicinfo and not a.limit:
            if not magi_path:
                raise SystemExit("--magi-only --write-comicinfo needs Magiv3 enabled")
            with open(magi_path) as f:
                doc = json.load(f)
            if not magi_covers(doc, a.input):
                raise SystemExit("Magiv3 output does not cover every page; not marking ComicInfo.xml")
            xml, changes = comicinfo.add_tags(comicinfo.read(a.input), ["Magiv"])
            if changes and not a.dry_run:
                comicinfo.replace_xml(a.input, xml)
            print("ComicInfo.xml: " + ("would add" if a.dry_run else "added") + " Magiv"
                  if changes else "ComicInfo.xml: Magiv already present", file=sys.stderr)
        return
    reuse = a.comicinfo_only or a.tags_only
    # A restored screenplay is finished: only --summary-only redoes part of it.
    read_pages = not reuse and not a.summary_only and not restored
    if a.series_cast and not reuse and not a.limit:
        absorb_series_cast(a, cfg)
    if not reuse and not (restored and not a.summary_only):
        if gate:
            gate.check_memory()
        magi_path = None if a.summary_only else run_magi(a, cfg, work)
        if cfg["magi"].get("sound_effects"):
            screenplay.SOUND_EFFECTS = cfg["magi"]["sound_effects"]
        now = versions(a, cfg)
        if not a.summary_only and not os.path.exists(os.path.join(work, "pages.raw.jsonl")):
            # Before the first page, so that a run that stops halfway is continued, not begun again.
            with open(os.path.join(work, "made_with.json"), "w") as f:
                json.dump({k: now[k] for k in ("magiv", "pages", "summary")}, f)
        screenplay.main(screenplay_argv(a, cfg, work, magi_path))
        made = _cached(work, "made_with.json")
        if a.summary_only and made:
            with open(os.path.join(work, "made_with.json"), "w") as f:
                json.dump(dict(made, summary=now["summary"]), f)

    with open(os.path.join(work, "summary.json")) as f:
        summary = json.load(f)
    with open(os.path.join(work, "pages.jsonl")) as f:
        named = [json.loads(line) for line in f]
    check, storyless = None, no_story(summary, named)
    if a.content_check or cfg["check"].get("content"):
        if not storyless and not (summary.get("index") or {}).get("synopsis"):
            raise SystemExit("the content check needs the story summary: run with --summary-only first")
        if storyless:
            print("no story in this book: the content check judges its pages", file=sys.stderr)
        check = check_content(a, cfg, work, summary, named if storyless else ())
    if a.series_cast and not a.limit and check and check.get("flagged"):
        path, _, _ = series_registry(a)
        if series_cast.drop_book(path, os.path.basename(a.input)):
            print(f"series cast: removed flagged chapter from {path}", file=sys.stderr)
    elif a.series_cast and not a.limit and not (stale == "saved" and in_series_cast(a)):
        named, summary = commit_series_cast(a, work, summary, named)
    if a.output or not reuse:
        with open(os.path.join(work, "screenplay.md")) as f:
            write(a.output or os.path.splitext(a.input)[0] + ".md", f.read())
    if a.cast:
        write(a.cast, cast_markdown(summary, named))
    if a.summary:
        md = summary_markdown(summary, named)
        if md is None:
            print("no story summary to write (--no-summary, or it failed: see summary.json)", file=sys.stderr)
        else:
            write(a.summary, md)
    if a.json:
        doc = dict(summary, cast=screenplay.named_cast(summary.get("cast") or {}), pages=named)
        write(a.json, json.dumps(doc, indent=1, ensure_ascii=False))
    a.write_tags = a.write_tags or a.remove_tags
    change = None
    if a.suggest_tags or a.write_tags or a.tags_only:
        if not storyless and not (summary.get("index") or {}).get("synopsis"):
            raise SystemExit("tags need the story summary: run with --summary-only first")
        change, _ = run_tags(a, cfg, work, summary, named)
    write_info = a.write_comicinfo or a.comicinfo_only
    if a.write_tags and not write_info and change["fields"] == change["before"]:
        print("ComicInfo.xml: tags already up to date", file=sys.stderr)
    elif write_info or a.write_tags:
        update_comicinfo(a, cfg, summary if write_info else None, named, change if a.write_tags else None)
    if check and writes_info(a):
        set_flagged(a.input, check["flagged"], a.dry_run)
    if a.sidecars and not a.limit and not summary.get("index_error"):
        save_screenplay(a, cfg, work, summary, named, read_pages, change)
    if summary.get("index_error"):
        print(f"warning: the story summary failed ({summary['index_error']}); "
              "rerun with --summary-only to retry it", file=sys.stderr)
    elif a.clean:
        shutil.rmtree(work, ignore_errors=True)
    if check and check["flagged"]:
        raise SystemExit(guard.EXIT_FLAGGED)


if __name__ == "__main__":
    main()
