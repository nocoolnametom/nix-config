"""Per-book output kept beside the CBZ, so it travels with the library and any tool can use it.

  <folder>/.magiv/<book>.json       Magiv3's marks for every page (people, text regions, OCR)
  <folder>/.screenplay/<book>.json  the screenplay: pages, cast, summary and the tag answers
  <folder>/.screenplay/<book>.md    the same, readable (skipped with --no-sidecar-markdown)

Each JSON file says which pages it is for (book_key: the pages' names, sizes and CRCs, so a
rewritten ComicInfo.xml or a moved book keeps it) and what made it. A file for other pages,
or for another Magiv3 revision, is ignored and made again. manga-photo (pkgs/manga-photo)
reads both; its copy of paths() and the formats must stay in step (a test checks).
"""
import json
import os

MAGIV_DIR = ".magiv"
SCREENPLAY_DIR = ".screenplay"
MAGIV_FORMAT = "build-cbz-summary/magiv 1"
SCREENPLAY_FORMAT = "build-cbz-summary/screenplay 1"
# Keys a screenplay file adds to the --json document; not part of the summary itself.
SCREENPLAY_META = ("format", "book_key", "tool", "date", "magiv", "raw_cast", "content_check", "tag_answers")


def paths(cbz):
    folder = os.path.dirname(os.path.abspath(cbz))
    stem = os.path.splitext(os.path.basename(cbz))[0]
    return {"magiv": os.path.join(folder, MAGIV_DIR, stem + ".json"),
            "screenplay": os.path.join(folder, SCREENPLAY_DIR, stem + ".json"),
            "markdown": os.path.join(folder, SCREENPLAY_DIR, stem + ".md")}


def magi_pages(doc):
    """The page records of Magiv3 output: a .magiv file (a document with "pages") or a bare list."""
    return doc["pages"] if isinstance(doc, dict) else doc


def load(path, fmt, book_key, **expect):
    """The document at path if it is in this format, for these pages, and matches expect
    (keys whose expected value is None are not checked); else None."""
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("format") != fmt or doc.get("book_key") != book_key:
        return None
    for k, v in expect.items():
        if v is not None and doc.get(k) != v:
            return None
    return doc


def write(path, text):
    """Write atomically (a temporary file, then rename), readable and writable by the folder's
    group: libraries are shared through a group. A new folder copies the book folder's mode,
    so a setgid folder's group carries over."""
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
    with open(tmp, "w") as f:
        f.write(text)
    os.chmod(tmp, (0o666 & ~umask) | 0o060)
    os.replace(tmp, path)


def remove(cbz):
    """Delete the book's sidecar files (a flagged book keeps nothing); empty folders go too."""
    for p in paths(cbz).values():
        if os.path.exists(p):
            os.remove(p)
    for d in (MAGIV_DIR, SCREENPLAY_DIR):
        try:
            os.rmdir(os.path.join(os.path.dirname(os.path.abspath(cbz)), d))
        except OSError:
            pass
