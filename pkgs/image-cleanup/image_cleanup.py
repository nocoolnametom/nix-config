"""image-cleanup: image inventory, review viewer, and manifest-driven deletion.

Subcommands:
  inventory  scan directories for .png/.jpg/.jpeg files, write a manifest CSV
  review     build a self-contained HTML review page from a manifest CSV
  delete     delete (default: dry run) entries from a review-exported JSONL list

No third-party dependencies: standard library only.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import stat
import struct
import sys
import tempfile
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path
from urllib import error as urlerror
from urllib.parse import quote as urlquote
from urllib import request as urlrequest

IMAGE_EXTS = {".png", ".jpg", ".jpeg"}
CSV_COLUMNS = [
    "path", "sha256", "size_bytes", "mtime_utc", "width", "height",
    "seed", "source", "prompt", "prompt_source", "sidecar_json",
    "invokeai_id", "stash_id", "notes",
]
INVOKEAI_LIMIT = 50
STASH_LIMIT = 50
HTTP_TIMEOUT = 10  # seconds


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------

def _inventory_parser():
    p = argparse.ArgumentParser(
        prog="image-cleanup inventory",
        description="Scan directories for .png/.jpg/.jpeg files, write a manifest CSV (read-only).",
    )
    p.add_argument("--root", action="append", required=True, metavar="DIR",
                   help="directory to scan recursively (repeatable)")
    p.add_argument("--out", required=True, metavar="MANIFEST.csv",
                   help="CSV manifest to write (written via temp+rename)")
    p.add_argument("--invokeai-url", default=None, metavar="URL",
                   help="InvokeAI base URL; enables InvokeAI annotation")
    p.add_argument("--invokeai-token", default=None, metavar="TOKEN",
                   help="InvokeAI bearer token; sent as the Authorization header")
    p.add_argument("--stash-url", default=None, metavar="URL",
                   help="Stash base URL; enables Stash annotation")
    p.add_argument("--stash-api-key-env", default="STASH_API_KEY", metavar="VAR",
                   help="env var holding the Stash bearer key (default: STASH_API_KEY)")
    return p


def _review_parser():
    p = argparse.ArgumentParser(
        prog="image-cleanup review",
        description="Build a self-contained HTML review page from a manifest CSV (read-only).",
    )
    p.add_argument("--manifest", required=True, metavar="MANIFEST.csv",
                   help="manifest CSV written by `inventory`")
    p.add_argument("--out", required=True, metavar="review.html",
                   help="HTML page to write (written via temp+rename)")
    p.add_argument("--terms", required=True, metavar="FILE",
                   help="file with one search term per line (required; fail closed)")
    p.add_argument("--serve", type=int, default=None, metavar="PORT",
                   help="serve the page and manifest files on 127.0.0.1:PORT after writing (blocking)")
    return p


def _delete_parser():
    p = argparse.ArgumentParser(
        prog="image-cleanup delete",
        description="Delete (default: dry run) entries from a review-exported JSONL list. "
                    "Only deletes what is listed.",
    )
    p.add_argument("--list", required=True, metavar="LIST.jsonl",
                   help="JSONL delete list written by the review viewer")
    p.add_argument("--root", action="append", required=True, metavar="DIR",
                   help="directory the listed paths must live under (repeatable)")
    p.add_argument("--apply", action="store_true",
                   help="actually perform deletions (default: dry run, no changes)")
    p.add_argument("--keep-prompts", action="store_true",
                   help="keep the sibling <stem>.json sidecar for local (comfyui) deletions")
    p.add_argument("--log", default=None, metavar="LOG.jsonl",
                   help="append one JSONL line per entry here (default: stdout)")
    return p


def build_parser():
    p = argparse.ArgumentParser(
        prog="image-cleanup",
        description="Image inventory, review viewer, and manifest-driven deletion.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("inventory", help="scan directories, write a manifest CSV")
    sub.add_parser("review", help="build a self-contained HTML review page")
    sub.add_parser("delete", help="delete (default dry run) entries from a JSONL list")
    return p


def die(msg, code=2):
    print(f"image-cleanup: error: {msg}", file=sys.stderr)
    sys.exit(code)


# ----------------------------------------------------------------------
# inventory
# ----------------------------------------------------------------------

def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(65536)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def _open_parent_dir_nofollow(real_path):
    """Open the directory containing a validated real file path, no-follow.

    Walks every component from the filesystem root with O_NOFOLLOW and
    O_DIRECTORY. A symlink swapped into the path after validation fails this
    open instead of redirecting later operations outside every --root, and
    operations through the returned descriptor cannot be redirected by a
    later swap either. Returns (dir_fd, basename); caller owns dir_fd.
    """
    path = os.path.abspath(real_path)
    head, name = os.path.split(path)
    dir_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in head.split(os.sep):
            if not component:
                continue
            next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        return dir_fd, name
    except Exception:
        os.close(dir_fd)
        raise


def _sha256_file_fd(dir_fd, name):
    """Hash `name` inside an anchored directory, no symlinks followed."""
    h = hashlib.sha256()
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        while True:
            block = os.read(fd, 65536)
            if not block:
                break
            h.update(block)
    finally:
        os.close(fd)
    return h.hexdigest()


def _png_dimensions(data):
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None, None
    pos = 8
    while pos + 8 <= len(data):
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        if ctype == b"IHDR":
            ihdr = data[pos + 8:pos + 8 + length]
            if len(ihdr) >= 8:
                w, h = struct.unpack(">II", ihdr[:8])
                return w, h
        pos += 12 + length
    return None, None


def _jpeg_dimensions(data):
    if data[:2] != b"\xff\xd8":
        return None, None
    pos = 2
    n = len(data)
    while pos < n:
        if data[pos] != 0xFF:
            pos += 1
            continue
        # skip fill bytes
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            return None, None
        marker = data[pos]
        pos += 1
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            continue  # standalone markers
        if marker == 0xDA:
            return None, None  # SOS: no dims here
        if pos + 2 > n:
            return None, None
        seglen = struct.unpack(">H", data[pos:pos + 2])[0]
        if seglen < 2:
            return None, None
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            # SOF marker: length(2) precision(1) height(2) width(2)
            if seglen >= 7 and pos + seglen <= n:
                seg = data[pos:pos + seglen]
                h, w = struct.unpack(">HH", seg[3:7])
                return w, h
        pos += seglen
    return None, None


def _png_text_chunks(data):
    """Yield (keyword, text) for every tEXt/iTXt chunk."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return
    pos = 8
    while pos + 8 <= len(data):
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        if pos + 12 + length > len(data):
            return
        chunk = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"tEXt":
            try:
                text = chunk.decode("latin-1")
                kw, _, body = text.partition("\x00")
                if kw:
                    yield kw, body
            except Exception:
                continue
        elif ctype == b"iTXt":
            try:
                if not chunk:
                    continue
                # keyword is the first NUL-terminated field
                end = chunk.index(b"\x00")
                kw = chunk[:end].decode("latin-1")
                start = end + 1
                comp_flag = chunk[start] if len(chunk) > start else 0
                start += 1
                method = chunk[start] if len(chunk) > start else 0
                start += 1
                # then NUL-terminated language tag and translated keyword
                for _ in range(2):
                    end = chunk.index(b"\x00", start)
                    start = end + 1
                text_raw = chunk[start:]
                if comp_flag == 1:
                    text_raw = zlib.decompress(text_raw)
                if kw:
                    yield kw, text_raw.decode("utf-8", errors="replace")
            except Exception:
                continue


def _extract_comfyui_prompt(data):
    """Returns (prompt, prompt_source): (text, 'png') or (raw_json, 'png-raw') or ('', '')."""
    prompt_raw = None
    for kw, body in _png_text_chunks(data):
        if kw == "prompt":
            prompt_raw = body
            break
    if prompt_raw is None:
        return "", ""
    try:
        graph = json.loads(prompt_raw)
    except Exception:
        return prompt_raw, "png-raw"
    if not isinstance(graph, dict):
        return prompt_raw, "png-raw"
    texts = []
    for node in graph.values():
        if not isinstance(node, dict):
            continue
        if node.get("class_type") != "CLIPTextEncode":
            continue
        inputs = node.get("inputs")
        if isinstance(inputs, dict) and isinstance(inputs.get("text"), str):
            texts.append(inputs["text"])
    if texts:
        return "\n".join(texts), "png"
    return prompt_raw, "png-raw"


def _sibling_json_prompt(image_path):
    """Returns (prompt, seed, sidecar_path) or ('', '', '').

    Prefers the sibling <stem>.json; otherwise falls back to the directory's
    image-prompt-loop log.json, selecting only the matching image entry.
    """
    try:
        sidecar = image_path.with_suffix(".json")
        if sidecar.is_file():
            result = _sibling_entries_prompt(sidecar, image_path, image_path.name)
            if result is not None:
                return result
            return "", "", ""
        # image-prompt-loop writes a shared log.json per output directory
        log_path = image_path.parent / "log.json"
        if not log_path.is_file():
            return "", "", ""
        return _sibling_entries_prompt(log_path, image_path, image_path.name, allow_fallback=False) or ("", "", "")
    except Exception:
        return "", "", ""


def _sibling_entries_prompt(sidecar, image_path, image_basename, allow_fallback=True):
    try:
        raw = json.loads(sidecar.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None
    return _prompt_from_sibling_entries(raw, sidecar, image_path, image_basename, allow_fallback)


def _prompt_from_sibling_entries(raw, sidecar, image_path, image_basename, allow_fallback=True):
    entries = []
    if isinstance(raw, list):
        entries = [e for e in raw if isinstance(e, dict)]
    elif isinstance(raw, dict):
        if isinstance(raw.get("rounds"), list):
            entries = [e for e in raw["rounds"] if isinstance(e, dict)]
            if isinstance(raw.get("best"), dict):
                entries.append(raw["best"])
        elif isinstance(raw.get("image"), str) or "prompt" in raw or "revised_prompt" in raw or "final_prompt" in raw:
            entries = [raw]
        else:
            entries = [raw] if raw else []

    # Prefer the entry whose image filename matches this file
    chosen = None
    for e in entries:
        img = e.get("image")
        if isinstance(img, str) and os.path.basename(img) == image_basename:
            chosen = e
            break
    if chosen is not None:
        for key in ("prompt", "revised_prompt", "final_prompt"):
            val = chosen.get(key)
            if isinstance(val, str) and val.strip():
                break
        else:
            val = ""
        seed = chosen.get("seed")
        seed = str(seed) if seed is not None else ""
        return val, seed, str(sidecar)

    # Fallback: last non-empty prompt across all entries
    if not allow_fallback:
        return "", "", ""
    for e in reversed(entries):
        for key in ("prompt", "revised_prompt", "final_prompt"):
            val = e.get(key)
            if isinstance(val, str) and val.strip():
                seed = e.get("seed")
                seed = str(seed) if seed is not None else ""
                return val, seed, str(sidecar)
    return "", "", ""


def _normalize_path(p):
    try:
        return os.path.normpath(os.path.abspath(p))
    except Exception:
        return p


def _fetch_http(url, timeout=HTTP_TIMEOUT, payload=None, headers=None, method=None):
    """Perform one HTTP request; return (status, raw body bytes).

    Raises on transport errors and on non-2xx responses (urlopen raises
    HTTPError). The caller decides what the response means.
    """
    if method is None:
        method = "POST" if payload is not None else "GET"
    req = urlrequest.Request(url, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req.add_header("Content-Type", "application/json")
    with urlrequest.urlopen(req, data=data, timeout=timeout) as resp:
        body = resp.read()
        status = resp.status
    return status, body


def _fetch_json(url, timeout=HTTP_TIMEOUT, payload=None, headers=None, method=None):
    _status, body = _fetch_http(url, timeout=timeout, payload=payload, headers=headers, method=method)
    return json.loads(body.decode("utf-8", errors="replace"))


def _invokeai_images(base_url, headers=None):
    """Paginate the InvokeAI image list. Raises on failure."""
    base = base_url.rstrip("/")
    images = []
    offset = 0
    seen = set()
    while True:
        url = f"{base}/api/v1/images?limit={INVOKEAI_LIMIT}&offset={offset}"
        data = _fetch_json(url, headers=headers)
        if isinstance(data, list):
            page = data
        elif isinstance(data, dict):
            page = data.get("items") or data.get("images") or data.get("results") or []
        else:
            page = []
        if not isinstance(page, list):
            return images
        for item in page:
            if isinstance(item, dict):
                images.append(item)
        if len(page) < INVOKEAI_LIMIT:
            break
        if offset in seen:
            break
        seen.add(offset)
        offset += INVOKEAI_LIMIT
    return images


def _invokeai_metadata(base_url, image_name, headers=None):
    """Fetch the generation metadata for one image. Returns {} on failure."""
    if not image_name:
        return {}
    base = base_url.rstrip("/")
    url = f"{base}/api/v1/images/i/{urlquote(str(image_name), safe='')}/metadata"
    try:
        data = _fetch_json(url, headers=headers)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _invokeai_annotations(base_url, paths, token=None):
    """Return {absolute_path: entry} for the given paths.

    Annotations match by unique image_name basename only. Generation metadata
    (prompt/seed) is fetched per matched image from the metadata endpoint.
    """
    headers = {"Authorization": f"Bearer {token}"} if token else None
    try:
        images = _invokeai_images(base_url, headers=headers)
    except Exception as e:
        print(f"image-cleanup: warn: invokeai query failed: {e}", file=sys.stderr)
        return {}
    by_name = {}
    name_counts = {}
    for item in images:
        name = item.get("image_name") or item.get("filename") or item.get("name") or item.get("file_name")
        if name:
            by_name[os.path.basename(str(name))] = item
            name_counts[os.path.basename(str(name))] = name_counts.get(os.path.basename(str(name)), 0) + 1
    path_counts = {}
    for p in paths:
        b = os.path.basename(p)
        path_counts[b] = path_counts.get(b, 0) + 1
    annotations = {}
    for p in paths:
        b = os.path.basename(p)
        # basename fallback only when unique on both sides
        if name_counts.get(b, 0) != 1 or path_counts.get(b, 0) != 1:
            continue
        item = by_name.get(b)
        if item is None:
            continue
        name = item.get("image_name") or item.get("filename") or item.get("name") or item.get("file_name")
        meta = _invokeai_metadata(base_url, name, headers=headers)
        entry = dict(item)
        if meta:
            entry["_metadata"] = meta
            prompt = meta.get("positive_prompt") or meta.get("prompt")
            seed = meta.get("seed")
            if prompt:
                entry["prompt"] = prompt
            if seed is not None and seed != "":
                entry["seed"] = seed
        annotations[p] = entry
    return annotations


def _stash_annotations(base_url, paths, api_key_env):
    """Return {absolute_path: entry} for the given paths.

    Uses the Stash GraphQL endpoint (POST /graphql) with an ApiKey header and
    the paginated findImages query. Entries are matched by unique basename.
    """
    api_key = os.environ.get(api_key_env)
    if not base_url or not api_key:
        if base_url and not api_key:
            print(f"image-cleanup: warn: stash api key env {api_key_env} not set; skipping stash", file=sys.stderr)
        return {}
    base = base_url.rstrip("/")
    graphql_url = f"{base}/graphql"
    headers = {"ApiKey": api_key, "Content-Type": "application/json"}
    images = []
    page = 1
    total = None
    while True:
        payload = {
            "query": (
                "query PullImages($filter: ImageFilterType) { "
                "findImages(filter: $filter) { "
                "images { id files { path } } total: count } }"
            ),
            "variables": {"filter": {"page": page, "per_page": STASH_LIMIT}},
        }
        try:
            body = _fetch_json(graphql_url, payload=payload, headers=headers)
        except Exception as e:
            print(f"image-cleanup: warn: stash query failed: {e}", file=sys.stderr)
            return {}
        if not isinstance(body, dict):
            print("image-cleanup: warn: stash query returned non-object", file=sys.stderr)
            return {}
        if body.get("errors"):
            print(f"image-cleanup: warn: stash query errors: {body.get('errors')}", file=sys.stderr)
            return {}
        data = body.get("data")
        if not isinstance(data, dict):
            print("image-cleanup: warn: stash query missing data", file=sys.stderr)
            return {}
        fi = data.get("findImages") or {}
        page_images = fi.get("images") or []
        if not isinstance(page_images, list):
            print("image-cleanup: warn: stash images field not a list", file=sys.stderr)
            return {}
        images.extend(i for i in page_images if isinstance(i, dict))
        t = fi.get("total")
        total = t if isinstance(t, int) else total
        if len(page_images) < STASH_LIMIT:
            break
        if isinstance(total, int) and page * STASH_LIMIT >= total:
            break
        page += 1

    def entry_paths(item):
        files = item.get("files")
        if isinstance(files, list):
            ps = [f.get("path") for f in files if isinstance(f, dict) and isinstance(f.get("path"), str)]
            return [q for q in ps if q]
        # tolerate a plain path field
        if isinstance(item.get("path"), str):
            return [item["path"]]
        return []

    by_path = {}
    by_basename = {}
    basename_counts = {}
    for item in images:
        for q in entry_paths(item):
            by_path[_normalize_path(q)] = by_path.get(_normalize_path(q), item)
            b = os.path.basename(q)
            by_basename.setdefault(b, []).append(item)
            basename_counts[b] = basename_counts.get(b, 0) + 1
    scanned_counts = {}
    for p in paths:
        b = os.path.basename(p)
        scanned_counts[b] = scanned_counts.get(b, 0) + 1

    annotations = {}
    for p in paths:
        norm = _normalize_path(p)
        if norm in by_path:
            annotations[p] = by_path[norm]
            continue
        b = os.path.basename(p)
        # basename fallback only when unique on both sides
        if basename_counts.get(b, 0) != 1 or scanned_counts.get(b, 0) != 1:
            continue
        items = by_basename.get(b) or []
        if len(items) == 1:
            annotations[p] = items[0]
    return annotations


def inventory(argv=None):
    if argv and argv[0] == "inventory":
        argv = argv[1:]
    args = _inventory_parser().parse_args(argv)

    out_path = Path(args.out)
    out_dir = out_path.parent
    if not out_dir.is_dir():
        die(f"--out destination directory does not exist: {out_dir}", 3)

    roots = []
    for r in args.root:
        root = Path(r).expanduser().resolve()
        if not root.is_dir():
            die(f"--root is not a directory: {r}", 2)
        roots.append(root)

    # Never write under a root. Resolve only the output's parent directory:
    # the output itself may be a symlink (rename replaces the directory entry),
    # and the entry's parent is what must not live in a root.
    out_parent_real = os.path.realpath(out_path.parent)
    for root in roots:
        root_real = os.path.realpath(root)
        if out_parent_real == root_real:
            die(f"--out must not be written under a scan root: {root}", 3)
        try:
            if os.path.commonpath([out_parent_real, root_real]) == root_real:
                die(f"--out must not be written under a scan root: {root}", 3)
        except ValueError:
            pass

    files = []
    skipped_symlinks = []
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(str(root), followlinks=False):
            kept = []
            for d in dirnames:
                full = os.path.join(dirpath, d)
                if os.path.islink(full):
                    skipped_symlinks.append(full)
                else:
                    kept.append(d)
            dirnames[:] = kept
            for f in filenames:
                full = os.path.join(dirpath, f)
                try:
                    if os.path.isfile(full) and not os.path.isdir(full):
                        files.append(Path(full))
                except Exception:
                    continue
    # Deduplicate: overlapping or repeated roots must yield one row per file.
    # Filter before claiming realpaths so a non-image file cannot deduplicate
    # a real image away (e.g. a preview.txt symlink to photo.png).
    seen_files = set()
    deduped_files = []
    for f in files:
        if f.suffix.lower() not in IMAGE_EXTS:
            continue
        key = os.path.realpath(str(f))
        if key in seen_files:
            continue
        seen_files.add(key)
        deduped_files.append(f)
    files = deduped_files
    skipped_symlinks = sorted({os.path.normpath(os.path.abspath(p)) for p in skipped_symlinks})

    for lst in skipped_symlinks:
        print(f"image-cleanup: skipping symlinked directory: {lst}", file=sys.stderr)

    # Optional sources
    invokeai_entries = {}
    inv_paths = [str(f) for f in files]
    if args.invokeai_url:
        invokeai_entries = _invokeai_annotations(args.invokeai_url, inv_paths, token=args.invokeai_token)

    stash_entries = {}
    if args.stash_url:
        stash_entries = _stash_annotations(args.stash_url, inv_paths, args.stash_api_key_env)

    rows = []
    for f in files:
        rel_notes = []
        if os.path.islink(f):
            # file symlinks are read but noted
            rel_notes.append("file-symlink")
        try:
            stat = f.stat()
        except Exception as e:
            rel_notes.append(f"stat-error: {e}")
            rows.append(_row(f, "", 0, "", "", "", "", "", "", "", "", "", "", ";".join(rel_notes)))
            continue
        try:
            sha = _sha256_file(f)
        except Exception as e:
            rel_notes.append(f"read-error: {e}")
            rows.append(_row(f, "", stat.st_size, "", "", "", "", "", "", "", "", "", "", ";".join(rel_notes)))
            continue
        mtime_iso = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()

        try:
            data = f.read_bytes()
        except Exception:
            data = b""
            rel_notes.append("read-error")

        suffix = f.suffix.lower()
        if suffix == ".png":
            w, h = _png_dimensions(data)
        else:
            w, h = _jpeg_dimensions(data)
        if w is None:
            rel_notes.append("dims-unknown")
            w = h = None

        seed = ""
        inv_id = ""
        stash_id = ""
        prompt = ""
        prompt_source = ""
        sidecar = ""
        notes_extra = []

        inv_entry = invokeai_entries.get(str(f))
        stash_entry = stash_entries.get(str(f))

        # PNG embedded prompt
        png_prompt = ""
        png_source = ""
        if suffix == ".png" and data:
            png_prompt, png_source = _extract_comfyui_prompt(data)

        # Sibling JSON
        sib_prompt, sib_seed, sib_sidecar = _sibling_json_prompt(f)

        if png_prompt or png_source:
            prompt = png_prompt
            prompt_source = png_source

        if sib_prompt:
            prompt = sib_prompt
            prompt_source = "sibling-json"
            sidecar = sib_sidecar
            if sib_seed:
                seed = sib_seed

        if inv_entry is not None:
            inv_id = inv_entry.get("image_name") or inv_entry.get("id", "")
            inv_prompt = inv_entry.get("prompt") or inv_entry.get("prompt_text") or ""
            inv_seed = inv_entry.get("seed")
            if inv_prompt:
                prompt = inv_prompt
                prompt_source = "invokeai-api"
                sidecar = ""
            else:
                # keep sibling/png prompt but still annotate source with invokeai_id
                if not prompt_source:
                    prompt_source = "invokeai-api"
            if inv_seed is not None and inv_seed != "":
                seed = str(inv_seed)
                prompt_source = prompt_source or "invokeai-api"
            if not prompt and inv_prompt:
                prompt = inv_prompt
                prompt_source = "invokeai-api"
            if not prompt_source:
                prompt_source = "invokeai-api"

        if stash_entry is not None:
            stash_id = stash_entry.get("id", "")
            stash_id = str(stash_id) if stash_id is not None else ""
            if not seed:
                stash_seed = stash_entry.get("seed")
                if stash_seed is not None and stash_seed != "":
                    seed = str(stash_seed)

        if not seed:
            # Best-effort: try PNG prompt for seed? No: PNG prompt is a raw JSON; no seed extraction.
            seed = seed or ""

        if not prompt:
            prompt = ""
            prompt_source = prompt_source or ""

        source = (
            "invokeai" if inv_id != "" else
            "stash" if stash_id != "" else
            "comfyui" if png_source in ("png", "png-raw") else
            "unknown"
        )

        if inv_id != "" and not prompt:
            prompt = ""

        notes = ";".join(rel_notes + notes_extra)
        rows.append(_row(f, sha, stat.st_size, mtime_iso, w, h, seed, source,
                         prompt, prompt_source, sidecar,
                         str(inv_id) if inv_id is not None else "",
                         stash_id, notes))

    # Skipped directory symlinks are recorded as notes-rows
    for lst in skipped_symlinks:
        rows.append(_row(Path(lst), "", None, "", "", "", "", "unknown", "", "", "", "", "", "skipped-symlink"))

    rows.sort(key=lambda r: r["path"])

    # Write manifest via temp+rename
    try:
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".image-cleanup-", suffix=".tmp", dir=str(out_dir))
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8", newline="") as tmp:
                writer = csv.DictWriter(tmp, fieldnames=CSV_COLUMNS, lineterminator="\n")
                writer.writeheader()
                for r in rows:
                    writer.writerow(r)
            os.rename(tmp_name, str(out_path))
        except Exception:
            try:
                os.unlink(tmp_name)
            except Exception:
                pass
            raise
    except Exception as e:
        die(f"cannot write manifest to {out_path}: {e}", 3)

    n_files = sum(1 for r in rows if r["notes"] != "skipped-symlink")
    n_skip = sum(1 for r in rows if r["notes"] == "skipped-symlink")
    print(f"image-cleanup: scanned {len(files)} files under {len(roots)} root(s); wrote {n_files} rows to {out_path}"
          + (f" ({n_skip} symlinked directories skipped)" if n_skip else ""),
          file=sys.stderr)


def _row(path, sha, size, mtime, w, h, seed, source, prompt, prompt_source, sidecar,
         invokeai_id, stash_id, notes):
    return {
        "path": str(path),
        "sha256": sha or "",
        "size_bytes": str(size) if size is not None and size >= 0 else "",
        "mtime_utc": mtime or "",
        "width": str(w) if w else "",
        "height": str(h) if h else "",
        "seed": str(seed) if seed else "",
        "source": source or "unknown",
        "prompt": prompt or "",
        "prompt_source": prompt_source or "",
        "sidecar_json": sidecar or "",
        "invokeai_id": str(invokeai_id) if invokeai_id is not None else "",
        "stash_id": str(stash_id) if stash_id is not None else "",
        "notes": notes or "",
    }


# ----------------------------------------------------------------------
# review
# ----------------------------------------------------------------------

def _load_manifest(path):
    p = Path(path)
    if not p.is_file():
        die(f"manifest not found: {path}", 2)
    try:
        with open(p, newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            rows = list(reader)
    except Exception as e:
        die(f"cannot read manifest {path}: {e}", 2)
    for r in rows:
        for col in CSV_COLUMNS:
            r.setdefault(col, "")
    return rows


def _load_terms(path):
    if path is None:
        die("--terms is required (no terms -> fail closed)", 2)
    p = Path(path)
    if not p.is_file():
        die(f"terms file not found: {path}", 2)
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as e:
        die(f"cannot read terms file {path}: {e}", 2)
    terms = []
    for line in lines:
        line = line.split("#", 1)[0].strip()
        if line:
            terms.append(line)
    if not terms:
        die(f"terms file has no terms: {path}", 2)
    return terms


def _normalize_prompt(p):
    return re.sub(r"\s+", " ", (p or "").strip().lower()).strip()


def _family_of(p):
    n = _normalize_prompt(p)
    return n if n else "(no prompt)"


def _group_manifest(rows, terms):
    """Returns list of families, each a dict with groups sorted."""
    term_lowers = [t.lower() for t in terms]
    families = {}
    for r in rows:
        if r.get("notes", "") == "skipped-symlink":
            continue  # skipped symlinks are inventory notes, not reviewable images
        prompt = r.get("prompt", "") or ""
        family = _family_of(prompt)
        seed = (r.get("seed") or "").strip()
        fam = families.setdefault(family, {"family": family, "groups": {}, "matched": False, "count": 0})
        fam["count"] += 1
        if any(t in prompt.lower() for t in term_lowers):
            fam["matched"] = True
        g = fam["groups"].setdefault(seed, {"seed": seed, "count": 0, "rows": []})
        g["count"] += 1
        g["rows"].append(r)

    for fam in families.values():
        fam["groups"] = sorted(fam["groups"].values(), key=lambda g: (-g["count"], g["seed"] or "(no seed)"))

    family_list = []
    for fam in families.values():
        fam["groups"] = list(fam["groups"])
        for g in fam["groups"]:
            g["rows"].sort(key=lambda r: r["path"])
        family_list.append(fam)

    family_list.sort(key=lambda f: (0 if f["matched"] else 1, -f["count"], f["family"]))
    return family_list


def _html_page(families, terms, serve=False):
    """Build the self-contained review HTML page. Returns (html, ordered_paths)."""
    data = []
    ordered_paths = []
    image_index = 0
    for fam in families:
        fam_dict = {
            "family": fam["family"],
            "matched": fam["matched"],
            "count": fam["count"],
            "groups": [],
        }
        for g in fam["groups"]:
            g_dict = {
                "seed": g["seed"],
                "count": g["count"],
                "rows": [],
            }
            for r in g["rows"]:
                idx = image_index
                image_index += 1
                ordered_paths.append(r["path"])
                g_dict["rows"].append({
                    "path": r["path"],
                    "abs": r["path"],
                    "sha256": r.get("sha256", ""),
                    "source": r.get("source", "unknown"),
                    "id": (int(r["invokeai_id"]) if r.get("invokeai_id", "").isdigit() else (r.get("invokeai_id") or None)),
                    "stash_id": int(r["stash_id"]) if r.get("stash_id", "").isdigit() else None,
                    "prompt": r.get("prompt", ""),
                    "src": (f"/file/{idx}" if serve else Path(r["path"]).expanduser().resolve().as_uri()),
                })
            fam_dict["groups"].append(g_dict)
        data.append(fam_dict)

    total_images = sum(f["count"] for f in families)
    matched_families = sum(1 for f in families if f["matched"])

    data_json = json.dumps(data, ensure_ascii=False)
    # Safe embedding inside <script>: escape every '<' as a JSON Unicode escape
    # (JSON.parse still recovers the original text). A literal '<' could end or
    # desync the script block (e.g. '<!--<script>' double-escaped state).
    data_json = data_json.replace("<", "\\u003c")

    env_note = "serve mode" if serve else "file:// mode"

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>image-cleanup review — {total_images} images, {len(families)} families</title>
<style>
  :root {{ --bg:#1e1f22; --card:#26272b; --fg:#e8e6e3; --muted:#9c9a95; --accent:#ffb454; --matched:#3ecf8e; }}
  * {{ box-sizing: border-box; }}
  body {{ background: var(--bg); color: var(--fg); font: 15px/1.45 system-ui, sans-serif; margin: 0; padding: 16px; }}
  h1 {{ font-size: 1.3rem; margin: 0 0 4px; }}
  .sub {{ color: var(--muted); margin-bottom: 12px; font-size: .9rem; }}
  .toolbar {{ position: sticky; top: 0; z-index: 10; display: flex; gap: 10px; align-items: center;
             background: var(--card); padding: 10px 12px; border: 1px solid #3a3b40; border-radius: 8px;
             margin-bottom: 14px; flex-wrap: wrap; }}
  .toolbar button {{ background: #33343a; color: var(--fg); border: 1px solid #4a4b51; border-radius: 6px;
                    padding: 6px 12px; font-size: .9rem; cursor: pointer; }}
  .toolbar button:hover {{ background: #3c3d44; }}
  .toolbar .primary {{ background: var(--accent); color: #1c1a17; border-color: #e0963a; font-weight: 600; }}
  .toolbar .count {{ color: var(--muted); margin-left: auto; font-size: .9rem; }}
  .family {{ background: var(--card); border: 1px solid #34353b; border-radius: 8px; margin-bottom: 12px; padding: 10px 12px; }}
  .family > h2 {{ font-size: 1.05rem; margin: 0 0 8px; word-break: break-word; line-height: 1.3; }}
  .family.matched {{ border-color: var(--matched); }}
  .badge {{ display: inline-block; background: var(--matched); color: #0f2019; font-size: .7rem; font-weight: 700;
           border-radius: 4px; padding: 2px 6px; margin-left: 8px; vertical-align: middle; }}
  .badge.dim {{ background: #3a3b40; color: var(--muted); }}
  .group {{ border-top: 1px dashed #3a3b40; padding: 8px 0 4px; }}
  .group-head {{ display: flex; align-items: center; gap: 8px; }}
  .seed {{ font-family: ui-monospace, monospace; color: var(--muted); font-size: .85rem; }}
  .img-list {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(190px, 1fr)); gap: 10px; margin-top: 8px; }}
  .img-card {{ background: #1a1b1e; border: 1px solid #34353b; border-radius: 6px; padding: 6px; }}
  .img-card img {{ width: 100%; height: 140px; object-fit: contain; background: #111; border-radius: 4px; }}
  .img-card .meta {{ font-size: .75rem; color: var(--muted); margin-top: 4px; word-break: break-all; font-family: ui-monospace, monospace; }}
  .img-card label {{ display: flex; align-items: flex-start; gap: 6px; cursor: pointer; }}
  .img-card input[type="checkbox"] {{ margin-top: 3px; accent-color: var(--accent); }}
  .group-toggle {{ cursor: pointer; user-select: none; }}
  .group-toggle:hover {{ color: var(--accent); }}
  .lazy-note {{ color: var(--muted); font-size: .8rem; padding: 6px 0; }}
  .cache-note {{ color: var(--muted); font-size: .75rem; margin-top: 10px; }}
  a {{ color: var(--accent); }}
</style>
</head>
<body>
<h1>image-cleanup review</h1>
<div class="sub">{total_images} images &middot; {matched_families} matched families &middot; {len(families)} families &middot; terms: {escape_html(', '.join(terms))} &middot; {env_note} &middot; not a thumbnail or copy: images are <code>file://</code>/served in place</div>
<div class="toolbar">
  <button id="exportBtn" class="primary">Export delete list</button>
  <button id="selectAllBtn">Select all groups</button>
  <button id="clearBtn">Clear</button>
  <span class="count" id="selCount">0 selected</span>
</div>
{"".join(_family_html_skeleton(fam, idx) for idx, fam in enumerate(families))}
<div class="cache-note">Groups render lazily as you expand them: images load on demand and stay out of the initial page load. Nothing here is copied or re-hosted.</div>
<script id="data" type="application/json">
{data_json}
</script>
<script>
(function () {{
  const DATA = JSON.parse(document.getElementById('data').textContent);
  const selCount = document.getElementById('selCount');
  const exportBtn = document.getElementById('exportBtn');
  const selectAllBtn = document.getElementById('selectAllBtn');
  const clearBtn = document.getElementById('clearBtn');

  function groupOf(el) {{ return el.closest('.group'); }}

  function updateCount() {{
    const boxes = document.querySelectorAll('.img-card input[type=checkbox]:checked');
    const n = boxes.length;
    selCount.textContent = n + ' selected';
    // sync group checkbox
    document.querySelectorAll('.group input[type=checkbox].group-check').forEach(cb => {{
      const group = cb.closest('.group');
      const imgs = group.querySelectorAll('.img-card input[type=checkbox]');
      const checked = group.querySelectorAll('.img-card input[type=checkbox]:checked');
      cb.indeterminate = checked.length > 0 && checked.length < imgs.length;
      cb.checked = imgs.length > 0 && checked.length === imgs.length;
    }});
  }}

  function selectGroup(group, check) {{
    group.querySelectorAll('.img-card input[type=checkbox]').forEach(cb => cb.checked = check);
    updateCount();
  }}

  function renderGroupImages(gData, groupEl) {{
    if (groupEl.dataset.rendered === '1') return;
    const grid = groupEl.querySelector('.img-list');
    gData.rows.forEach((row, i) => {{
      const card = document.createElement('div');
      card.className = 'img-card';
      const label = document.createElement('label');
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.className = 'img-check';
      cb.dataset.path = row.abs;
      cb.dataset.sha256 = row.sha256;
      cb.dataset.source = row.source || 'unknown';
      cb.dataset.id = row.id !== null && row.id !== undefined ? String(row.id) : '';
      cb.dataset.stashId = row.stash_id !== null && row.stash_id !== undefined ? String(row.stash_id) : '';
      cb.addEventListener('change', updateCount);
      const img = document.createElement('img');
      img.src = row.src;
      img.alt = row.abs;
      img.loading = 'lazy';
      img.addEventListener('error', () => {{ img.style.display = 'none'; }});
      const meta = document.createElement('div');
      meta.className = 'meta';
      meta.textContent = row.abs;
      label.appendChild(cb);
      label.appendChild(img);
      label.appendChild(meta);
      card.appendChild(label);
      grid.appendChild(card);
    }});
    groupEl.dataset.rendered = '1';
  }}

  function toggleGroup(g, groupEl) {{
    if (groupEl.dataset.rendered === '1') {{
      const list = groupEl.querySelector('.img-list');
      list.style.display = list.style.display === 'none' ? '' : 'none';
      return;
    }}
    renderGroupImages(g, groupEl);
    groupEl.querySelector('.img-list').style.display = '';
    updateCount();
  }}

  // wire family/group headers
  document.querySelectorAll('.group').forEach(groupEl => {{
    const famIdx = +groupEl.dataset.fam;
    const grpIdx = +groupEl.dataset.grp;
    const gData = DATA[famIdx].groups[grpIdx];
    const toggle = groupEl.querySelector('.group-toggle');
    toggle.addEventListener('click', (e) => {{
      if (e.target.tagName === 'INPUT') return; // selection handled by change
      e.preventDefault(); // don't forward the label click to the checkbox
      toggleGroup(gData, groupEl);
    }});
    const groupCheck = groupEl.querySelector('.group-check');
    groupCheck.addEventListener('change', () => {{
      if (groupCheck.indeterminate) {{ groupCheck.checked = true; groupCheck.indeterminate = false; }}
      const check = groupCheck.checked;
      if (!groupEl.dataset.rendered) {{ toggleGroup(gData, groupEl); }}
      selectGroup(groupEl, check);
    }});
  }});

  selectAllBtn.addEventListener('click', () => {{
    document.querySelectorAll('.group').forEach(groupEl => {{
      if (!groupEl.dataset.rendered) {{
        const famIdx = +groupEl.dataset.fam;
        const grpIdx = +groupEl.dataset.grp;
        renderGroupImages(DATA[famIdx].groups[grpIdx], groupEl);
        groupEl.querySelector('.img-list').style.display = '';
      }}
      groupEl.querySelectorAll('.img-card input[type=checkbox]').forEach(cb => cb.checked = true);
    }});
    updateCount();
  }});

  clearBtn.addEventListener('click', () => {{
    document.querySelectorAll('.img-card input[type=checkbox]').forEach(cb => cb.checked = false);
    updateCount();
  }});

  exportBtn.addEventListener('click', () => {{
    const rows = [];
    document.querySelectorAll('.img-card input[type=checkbox]:checked').forEach(cb => {{
      const source = cb.dataset.source;
      if (source !== 'comfyui' && source !== 'invokeai' && source !== 'stash') return; // unknown not exportable
      const id = cb.dataset.id
        ? (/^\\d+$/.test(cb.dataset.id) ? parseInt(cb.dataset.id, 10) : cb.dataset.id)
        : (cb.dataset.stashId ? (/^\\d+$/.test(cb.dataset.stashId) ? parseInt(cb.dataset.stashId, 10) : cb.dataset.stashId) : null);
      rows.push({{ path: cb.dataset.path, sha256: cb.dataset.sha256, source: source, id: id, action: 'delete' }});
    }});
    if (rows.length === 0) {{
      alert('Nothing selected to export.');
      return;
    }}
    const jsonl = rows.map(r => JSON.stringify(r)).join('\\n') + '\\n';
    const blob = new Blob([jsonl], {{ type: 'application/jsonl' }});
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'delete-list.jsonl';
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  }});

  updateCount();
}})();
</script>
</body>
</html>"""
    return html, ordered_paths


def _family_html_skeleton(fam, idx):
    matched_badge = '<span class="badge">matched</span>' if fam["matched"] else '<span class="badge dim">unmatched</span>'
    groups_html = []
    for gi, g in enumerate(fam["groups"]):
        seed_label = g["seed"] if g["seed"] else "(no seed)"
        groups_html.append(f"""    <div class="group" data-fam="{idx}" data-grp="{gi}">
      <div class="group-head">
        <label class="group-toggle" title="click to load this group">
          <input type="checkbox" class="group-check">
          <span class="seed">seed: {escape_html(seed_label)}</span>
          <span class="muted">&middot; {g["count"]} image{"s" if g["count"] != 1 else ""}</span>
        </label>
      </div>
      <div class="img-list" style="display:none"></div>
    </div>""")
    groups_html = "\n".join(groups_html)
    return f"""<section class="family{" matched" if fam["matched"] else ""}">
  <h2>{escape_html(fam["family"])}{matched_badge} <span class="muted">&middot; {fam["count"]} images</span></h2>
{groups_html}
</section>"""


def escape_html(s):
    import html as _html
    return _html.escape(str(s))


def _serve_page(html_path, paths, port):
    """Serve the HTML and the exact manifest-named files on 127.0.0.1:PORT. Blocks."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    html_bytes = Path(html_path).read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype, extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send(200, html_bytes, "text/html; charset=utf-8")
                return
            m = re.fullmatch(r"/file/(\d+)", path)
            if m:
                idx = int(m.group(1))
                if idx < len(paths):
                    fpath = paths[idx]
                    try:
                        with open(fpath, "rb") as fh:
                            body = fh.read()
                        self._send(200, body, "image/png" if fpath.lower().endswith((".png", ".jpg", ".jpeg")) else "application/octet-stream")
                        return
                    except Exception:
                        self._send(404, b"not found", "text/plain")
                        return
                self._send(404, b"not found", "text/plain")
                return
            self._send(404, b"not found", "text/plain")

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"image-cleanup: serving on http://127.0.0.1:{port}/ ({len(paths)} images)", file=sys.stderr)
    print(f"image-cleanup: tunnel: ssh -L {port}:127.0.0.1:{port} <host>", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def review(argv=None):
    if argv and argv[0] == "review":
        argv = argv[1:]
    args = _review_parser().parse_args(argv)

    if args.serve is not None and not (1 <= args.serve <= 65535):
        die("--serve port out of range: %s" % args.serve, 2)

    rows = _load_manifest(args.manifest)
    terms = _load_terms(args.terms)

    families = _group_manifest(rows, terms)

    out_path = Path(args.out)
    out_real = os.path.realpath(out_path)

    # Never write over an input: manifest, terms file, or any listed image
    in_real = set()
    in_real.add(os.path.realpath(args.manifest))
    in_real.add(os.path.realpath(args.terms))
    for r in rows:
        if r.get("path"):
            try:
                in_real.add(os.path.realpath(r["path"]))
            except Exception:
                pass
    if out_real in in_real:
        die(f"--out must not be an input file: {out_path}", 3)
    out_dir = out_path.parent
    if not out_dir.is_dir():
        die(f"--out destination directory does not exist: {out_dir}", 3)

    html, ordered_paths = _html_page(families, terms, serve=args.serve is not None)
    try:
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".image-cleanup-", suffix=".tmp", dir=str(out_dir))
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as tmp:
                tmp.write(html)
            os.rename(tmp_name, str(out_path))
        except Exception:
            try:
                os.unlink(tmp_name)
            except Exception:
                pass
            raise
    except Exception as e:
        die(f"cannot write review page to {out_path}: {e}", 3)

    n_rows = sum(f["count"] for f in families)
    matched = sum(1 for f in families if f["matched"])
    print(f"image-cleanup: wrote {out_path}: {n_rows} images, {len(families)} families, {matched} matched", file=sys.stderr)

    if args.serve is not None:
        _serve_page(str(out_path), ordered_paths, args.serve)


# ----------------------------------------------------------------------
# delete
# ----------------------------------------------------------------------

STASH_DELETE_QUERY = "mutation ImageDestroy($input: ImageDestroyInput!) { imageDestroy(input: $input) }"


def _same_file(a, b):
    """True if two paths refer to the same file (hard links included)."""
    try:
        return os.path.lexists(a) and os.path.lexists(b) and os.path.samefile(a, b)
    except OSError:
        return False


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _stash_delete(base_url, api_key, entry_id):
    """Delete one image via the Stash GraphQL imageDestroy mutation.

    The Stash id is passed exactly as received from the list (GraphQL ID); the
    id alone identifies the record, never a path.
    """
    payload = {
        "query": STASH_DELETE_QUERY,
        "variables": {"input": {"id": str(entry_id), "delete_file": True, "delete_generated": True}},
    }
    headers = {"ApiKey": api_key, "Content-Type": "application/json"}
    try:
        body = _fetch_json(f"{base_url.rstrip('/')}/graphql", payload=payload, headers=headers)
    except Exception as e:
        return False, str(e)
    if not isinstance(body, dict):
        return False, "response was not an object"
    errors = body.get("errors")
    if errors:
        return False, f"server errors: {errors}"
    data = body.get("data")
    if not isinstance(data, dict):
        return False, "response missing data"
    if data.get("imageDestroy") is True:
        return True, ""
    return False, f"imageDestroy did not return true: {data.get('imageDestroy')!r}"


def _invokeai_delete(base_url, token, image_name):
    """Delete one image via the InvokeAI REST delete endpoint (by image name).

    Success is decided from the HTTP response alone: the endpoint may answer
    with an empty body (e.g. 204 No Content), which is not parseable as JSON.
    """
    url = f"{base_url.rstrip('/')}/api/v1/images/i/{urlquote(str(image_name), safe='')}"
    headers = {"Authorization": f"Bearer {token}"} if token else None
    try:
        status, _body = _fetch_http(url, method="DELETE", headers=headers)
    except Exception as e:
        return False, str(e)
    if not 200 <= status < 300:
        return False, f"unexpected HTTP status: {status}"
    return True, ""


def _load_delete_list(list_path):
    """Read and structurally validate a JSONL delete list. Refuses the whole run."""
    try:
        lines = list_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as e:
        die(f"cannot read --list {list_path}: {e}", 2)
    entries = []
    for lineno, raw in enumerate(lines, 1):
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except Exception as e:
            die(f"--list line {lineno}: not valid JSON: {e}", 2)
        if not isinstance(obj, dict):
            die(f"--list line {lineno}: entry must be a JSON object", 2)
        for key in ("path", "source", "action"):
            if key not in obj:
                die(f"--list line {lineno}: missing required field '{key}'", 2)
        path = obj.get("path")
        if not isinstance(path, str) or not path:
            die(f"--list line {lineno}: 'path' must be a non-empty string", 2)
        source = obj.get("source")
        if source not in ("comfyui", "invokeai", "stash"):
            die(f"--list line {lineno}: 'source' must be comfyui, invokeai or stash", 2)
        if obj.get("action") != "delete":
            die(f"--list line {lineno}: only 'delete' actions are supported", 2)
        sha = obj.get("sha256")
        if sha is not None and not isinstance(sha, str):
            die(f"--list line {lineno}: 'sha256' must be a string", 2)
        ident = obj.get("id")
        if isinstance(ident, bool) or not isinstance(ident, (int, str)) and ident is not None:
            die(f"--list line {lineno}: 'id' must be an integer, a string, or null", 2)
        entries.append({"path": path, "source": source, "sha256": sha or "", "id": ident, "lineno": lineno})
    return entries


def _check_entry_paths(entries, roots):
    """Whole-run validation: roots, absoluteness, containment, file kind."""
    valid = []
    for e in entries:
        lineno = e["lineno"]
        raw_path = e["path"]
        if not os.path.isabs(raw_path):
            die(f"--list line {lineno}: 'path' must be absolute: {raw_path!r}", 2)
        real = os.path.realpath(raw_path)
        if os.path.lexists(raw_path):
            if os.path.islink(raw_path):
                die(f"--list line {lineno}: entry is a symlink: {raw_path}", 2)
            if os.path.isdir(real):
                die(f"--list line {lineno}: entry is a directory: {raw_path}", 2)
            if not os.path.isfile(real):
                die(f"--list line {lineno}: entry is not a regular file: {raw_path}", 2)
        in_root = False
        for root in roots:
            try:
                if os.path.commonpath([root, real]) == root:
                    in_root = True
                    break
            except ValueError:
                continue
        if not in_root:
            die(f"--list line {lineno}: path is not under any --root: {raw_path}", 2)
        e["_real"] = real
        valid.append(e)
    return valid


def delete(argv=None):
    if argv and argv[0] == "delete":
        argv = argv[1:]
    args = _delete_parser().parse_args(argv)

    list_path = Path(args.list)
    if not list_path.is_file():
        die(f"--list not found: {args.list}", 2)

    roots = []
    for r in args.root:
        realpath = os.path.realpath(str(Path(r).expanduser()))
        if os.path.isdir(realpath) and realpath not in roots:
            roots.append(realpath)
        elif not os.path.isdir(realpath):
            die(f"--root is not a directory: {r}", 2)

    entries = _load_delete_list(list_path)
    valid = _check_entry_paths(entries, roots)

    # The log file is append-only and must never absorb an image or the list.
    log_path = Path(args.log) if args.log else None
    if log_path is not None:
        log_resolved = os.path.realpath(str(log_path))
        if log_resolved == os.path.realpath(str(list_path)):
            die(f"--log must not be the --list file: {log_path}", 2)
        listed = {e["_real"] for e in valid}
        if log_resolved in listed:
            die(f"--log must not be a listed path: {log_path}", 2)
        if os.path.lexists(log_path):
            if os.path.islink(log_path):
                die(f"--log must not be a symlink: {log_path}", 2)
            if not os.path.isfile(log_path):
                die(f"--log must be a regular file: {log_path}", 2)
            # Realpath comparison cannot see hard links: an existing log that
            # shares an inode with the list or a listed file would be appended
            # to, corrupting the input even in dry run.
            if _same_file(log_path, list_path):
                die(f"--log must not be the --list file (hard link): {log_path}", 2)
            for e in valid:
                if _same_file(log_path, e["path"]):
                    die(f"--log must not be a listed path (hard link): {log_path}", 2)
        try:
            logf = open(log_path, "a", encoding="utf-8")
        except Exception as e:
            die(f"cannot open --log {log_path}: {e}", 2)
    else:
        logf = sys.stdout

    deleted = would_delete = skipped = failed = 0
    seen = set()

    def emit(action, path, sha256, source, ident, result="", error=""):
        line = {
            "ts_utc": _now_iso(),
            "action": action,
            "path": path,
            "sha256": sha256 or "",
            "source": source,
            "id": ident,
            "result": result,
            "error": error,
        }
        print(json.dumps(line, ensure_ascii=False), file=logf)
        logf.flush()

    for e in valid:
        real = e["_real"]
        raw_path = e["path"]
        if real in seen:
            skipped += 1
            emit("skip", raw_path, e["sha256"], e["source"], e["id"], "duplicate path")
            continue
        seen.add(real)

        needs_api = e["source"] in ("stash", "invokeai")
        file_missing = not os.path.lexists(raw_path)

        # Anchor hashing and deletion to the preflight-validated real path
        # through a no-follow directory descriptor: a symlink swapped into
        # the path afterwards must not redirect them outside every --root.
        anchor = None
        if not file_missing:
            try:
                anchor = _open_parent_dir_nofollow(real)
            except Exception as ex:
                failed += 1
                emit("error", raw_path, e["sha256"], e["source"], e["id"], "",
                     f"cannot anchor path: {ex}")
                continue
        try:
            sha_bad = False
            if anchor is not None and e["sha256"]:
                anchor_fd, anchor_name = anchor
                try:
                    actual = _sha256_file_fd(anchor_fd, anchor_name)
                except Exception:
                    actual = None
                if actual != e["sha256"]:
                    sha_bad = True

            if needs_api and e["id"] is None:
                failed += 1
                emit("error", raw_path, e["sha256"], e["source"], e["id"], "",
                     f"{e['source']} entry has no id")
                continue

            if sha_bad:
                failed += 1
                emit("error", raw_path, e["sha256"], e["source"], e["id"], "sha256 mismatch",
                     "sha256 mismatch")
                continue

            if not args.apply:
                if file_missing and not needs_api:
                    skipped += 1
                    emit("skip", raw_path, e["sha256"], e["source"], e["id"], "missing file")
                    continue
                would_delete += 1
                emit("would-delete", raw_path, e["sha256"], e["source"], e["id"], "planned")
                continue

            # apply mode
            if file_missing:
                if not needs_api:
                    skipped += 1
                    emit("skip", raw_path, e["sha256"], e["source"], e["id"], "missing file")
                    continue
                # The record may outlive the file: still attempt the API delete.
                if e["source"] == "stash":
                    base = os.environ.get("STASH_URL")
                    key = os.environ.get("STASH_API_KEY")
                else:
                    base = os.environ.get("INVOKEAI_URL")
                    key = os.environ.get("INVOKEAI_TOKEN")
                if not base or (e["source"] == "stash" and not key):
                    failed += 1
                    emit("error", raw_path, e["sha256"], e["source"], e["id"], "",
                         "missing env: STASH_URL/STASH_API_KEY" if e["source"] == "stash" else "missing env: INVOKEAI_URL")
                    continue
                ok, detail = _stash_delete(base, key, e["id"]) if e["source"] == "stash" else _invokeai_delete(base, key, e["id"])
                if ok:
                    deleted += 1
                    emit("delete", raw_path, e["sha256"], e["source"], e["id"], "API delete ok")
                else:
                    failed += 1
                    emit("error", raw_path, e["sha256"], e["source"], e["id"], "", detail)
                continue

            # apply mode, file exists
            if e["source"] == "comfyui":
                anchor_fd, anchor_name = anchor
                try:
                    os.unlink(anchor_name, dir_fd=anchor_fd)
                except Exception as ex:
                    failed += 1
                    emit("error", raw_path, e["sha256"], e["source"], e["id"], "", f"unlink failed: {ex}")
                    continue
                sidecar_name = os.path.splitext(anchor_name)[0] + ".json"
                result = "deleted"
                if args.keep_prompts:
                    result = "deleted (prompts kept)"
                else:
                    try:
                        st = os.stat(sidecar_name, dir_fd=anchor_fd, follow_symlinks=False)
                        if not stat.S_ISREG(st.st_mode):
                            result = "deleted (kept symlinked/non-regular sidecar)"
                        else:
                            os.unlink(sidecar_name, dir_fd=anchor_fd)
                            result = "deleted (file + sidecar)"
                    except FileNotFoundError:
                        pass
                    except Exception as ex:
                        failed += 1
                        emit("error", raw_path, e["sha256"], e["source"], e["id"], result,
                             f"sidecar unlink failed: {ex}")
                        continue
                deleted += 1
                emit("delete", raw_path, e["sha256"], e["source"], e["id"], result)
                continue

            # API sources: the API owns the file; never unlink locally.
            if e["source"] == "stash":
                base = os.environ.get("STASH_URL")
                key = os.environ.get("STASH_API_KEY")
            else:
                base = os.environ.get("INVOKEAI_URL")
                key = os.environ.get("INVOKEAI_TOKEN")
            if not base or (e["source"] == "stash" and not key):
                failed += 1
                emit("error", raw_path, e["sha256"], e["source"], e["id"], "",
                     "missing env: STASH_URL/STASH_API_KEY" if e["source"] == "stash" else "missing env: INVOKEAI_URL")
                continue
            ok, detail = _stash_delete(base, key, e["id"]) if e["source"] == "stash" else _invokeai_delete(base, key, e["id"])
            if ok:
                deleted += 1
                emit("delete", raw_path, e["sha256"], e["source"], e["id"], "API delete ok")
            else:
                failed += 1
                emit("error", raw_path, e["sha256"], e["source"], e["id"], "", detail)
                continue
        finally:
            if anchor is not None:
                try:
                    os.close(anchor[0])
                except Exception:
                    pass

    print(f"image-cleanup delete: deleted {deleted}, would-delete {would_delete}, skipped {skipped}, failed {failed}",
          file=sys.stderr)
    if log_path is not None:
        try:
            logf.close()
        except Exception:
            pass
    if failed:
        sys.exit(1)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in ("inventory", "review", "delete"):
        build_parser().parse_args(argv)  # exits 2 on usage error
        return
    cmd, rest = argv[0], argv[1:]
    if cmd == "inventory":
        inventory(rest)
    elif cmd == "review":
        review(rest)
    else:
        delete(rest)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        print(f"image-cleanup: error: {e}", file=sys.stderr)
        sys.exit(2)
