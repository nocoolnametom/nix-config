"""build-cbz-summary: a CBZ comic or manga into a searchable screenplay with a plot summary.

  build-cbz-summary -i BOOK.cbz [-o BOOK.md] [--cast CAST.md] [--summary SUMMARY.md] [--json BOOK.json]

Steps:
  1. Magiv3 (magi.py, on the CPU) finds the people, text regions and their text on every page.
  2. A vision LLM (screenplay.py, an OpenAI-style chat API) reads the pages two at a time,
     with those marks drawn on, and writes each panel: setting, what happens, every line of
     dialogue with its speaker, sound effects, and evidence for character names.
  3. Character names are settled by a vote over all the evidence; split IDs are merged.
  4. A text-only pass writes the story summary: synopsis, cast, scene-by-scene plot,
     chapters, themes and keywords.

Outputs: -o is the screenplay with the summary at its end (default: BOOK.md beside the
book). --cast, --summary and --json write extra files: the cast list, the summary alone,
and everything as one JSON document (pages, cast, summary) for search indexing.

Work files (Magi's output, pages read so far, the model's answers) go in a work folder
(default ~/.cache/build-cbz-summary/<book>-<hash>), kept after the run unless --clean. A run
that stops part way resumes from there when started again; --fresh starts over.
manga-photo (pkgs/manga-photo) finds this folder from the book's path and reads magi.json
and the screenplay from it, so keep it (no --clean) for books you mean to render.
--summary-only rewrites just the summary.

Settings come from /etc/build-cbz-summary/config.toml, then
~/.config/build-cbz-summary/config.toml, then each --config FILE, then the flags:

  [llm]
  url = "http://127.0.0.1:13305/api/v1"   # OpenAI-style API
  model = "<vision model as /models lists it>"
  api_key_file = "/run/secrets/..."        # or env LEMONADE_API_KEY
  [magi]
  repo = "ragavsachdeva/magiv3"
  revision = "<commit>"                    # the snapshot in hf_hub_cache
  hf_hub_cache = "/var/lib/.../hf/hub"     # loaded offline from here
  threads = 16
"""
import argparse
import hashlib
import json
import os
import shutil
import sys
import tomllib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import screenplay  # noqa: E402

# Overridable so tests never read the host's config.
SYSTEM_CONFIG = os.environ.get("BUILD_CBZ_SUMMARY_SYSTEM_CONFIG", "/etc/build-cbz-summary/config.toml")


def load_config(extra):
    cfg = {"llm": {}, "magi": {}}
    user = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                        "build-cbz-summary", "config.toml")
    for path in [SYSTEM_CONFIG, user] + list(extra):
        if not os.path.exists(path):
            if path in extra:
                raise SystemExit(f"config file not found: {path}")
            continue
        with open(path, "rb") as f:
            data = tomllib.load(f)
        for section in ("llm", "magi"):
            cfg[section].update(data.get(section) or {})
    return cfg


def default_work(cbz):
    st = os.stat(cbz)
    key = hashlib.sha1(f"{os.path.abspath(cbz)}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()[:10]
    stem = os.path.splitext(os.path.basename(cbz))[0]
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "build-cbz-summary", f"{stem}-{key}")


def parse_args(argv):
    ap = argparse.ArgumentParser(prog="build-cbz-summary", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="See the top of build_cbz_summary.py for the config file format.")
    io_ = ap.add_argument_group("input and output")
    io_.add_argument("-i", "--input", required=True, help="the CBZ to read")
    io_.add_argument("-o", "--output", help="screenplay + summary, Markdown (default: the book's name with .md)")
    io_.add_argument("--cast", help="also write the cast list (Markdown) here")
    io_.add_argument("--summary", help="also write the story summary alone (Markdown) here")
    io_.add_argument("--json", help="also write pages, cast and summary as one JSON document here")
    io_.add_argument("--work", help="work folder (default: ~/.cache/build-cbz-summary/<book>-<hash>)")
    io_.add_argument("--fresh", action="store_true", help="discard earlier work for this book and start over")
    io_.add_argument("--clean", action="store_true",
                     help="delete the work folder after a finished run (it is kept by default, for --summary-only)")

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
    magi.add_argument("--threads", type=int, help="CPU threads for the detector")
    magi.add_argument("--device", default="cpu", help="torch device for the detector (default cpu)")

    ap.add_argument("--config", action="append", default=[], help="extra config file (TOML), may repeat")
    return ap.parse_args(argv)


def run_magi(a, cfg, work):
    """Path of the Magiv3 output for this book, running the detector if needed (None with --no-magi)."""
    if a.no_magi:
        return None
    if a.magi:
        return a.magi
    out = os.path.join(work, "magi.json")
    # Always through detect: it keeps the pages already in magi.json and reads only missing
    # ones (a --limit run leaves some), loading the model only if there are any.
    m = cfg["magi"]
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
    if not a.summary_only and os.path.exists(os.path.join(work, "pages.raw.jsonl")):
        argv.append("--resume")
    return argv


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


def main(argv=None):
    a = parse_args(argv)
    if not os.path.isfile(a.input):
        raise SystemExit(f"not a file: {a.input}")
    cfg = load_config(a.config)
    work = a.work or default_work(a.input)
    if a.fresh and os.path.isdir(work):
        shutil.rmtree(work)
    os.makedirs(work, exist_ok=True)
    print(f"work folder: {work}", file=sys.stderr)

    if a.summary_only and not os.path.exists(os.path.join(work, "summary.json")):
        raise SystemExit(f"--summary-only needs a finished run in {work}")
    magi_path = None if a.summary_only else run_magi(a, cfg, work)
    screenplay.main(screenplay_argv(a, cfg, work, magi_path))

    with open(os.path.join(work, "summary.json")) as f:
        summary = json.load(f)
    with open(os.path.join(work, "pages.jsonl")) as f:
        named = [json.loads(line) for line in f]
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
    if summary.get("index_error"):
        print(f"warning: the story summary failed ({summary['index_error']}); "
              "rerun with --summary-only to retry it", file=sys.stderr)
    elif a.clean:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
