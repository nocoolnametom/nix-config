"""Tests for image-cleanup. Fails offline: no network, no services.

Run from the package directory:
    python3 -m unittest -v test_image_cleanup.py
"""

import http.server
import json
import os
import socket
import shutil
import struct
import sys
import tempfile
import threading
import unittest
import zlib
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock
from urllib import error as urlerror
from urllib import request as urlrequest

sys.path.insert(0, str(Path(__file__).parent))
import image_cleanup


# ----------------------------------------------------------------------
# Synthetic fixtures
# ----------------------------------------------------------------------

def _png_chunk(ctype, data):
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xffffffff)


def make_png(width=8, height=6, chunks=()):
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    parts = [sig, _png_chunk(b"IHDR", ihdr)]
    for tag, payload in chunks:
        parts.append(_png_chunk(tag, payload))
    parts.append(_png_chunk(b"IEND", b""))
    return b"".join(parts)


def make_text_chunk(keyword, text):
    return b"tEXt", keyword.encode("latin-1") + b"\x00" + text.encode("latin-1")


def make_compressed_itxt_chunk(keyword, text):
    comp = zlib.compress(text.encode("utf-8"))
    payload = (keyword.encode("latin-1") + b"\x00"
               + b"\x01" + b"\x00"
               + b"\x00" + b"\x00"
               + comp)
    return b"iTXt", payload


def make_jpeg(width=4, height=3):
    soi = b"\xff\xd8"
    jfif = b"\xff\xe0" + struct.pack(">H", 17) + b"JFIF\x00" + b"\x10\x00\x01\x00\x00\x01\x00\x01\x00\x00"
    sof = (b"\xff\xc0" + struct.pack(">H", 17) + b"\x08"
           + struct.pack(">HH", height, width)
           + b"\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00")
    eos = b"\xff\xd9"
    return soi + jfif + sof + eos


def comfyui_prompt_json(*texts):
    nodes = {}
    for i, text in enumerate(texts):
        nodes[str(100 + i)] = {"class_type": "CLIPTextEncode", "inputs": {"text": text}}
    return json.dumps(nodes)


def write_file(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")


def _localhost_reachable():
    """Probe: 127.0.0.1 may be refused entirely in sandboxes (no loopback)."""
    try:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        c = socket.socket()
        c.settimeout(0.5)
        c.connect(("127.0.0.1", port))
        c.close()
        s.close()
        return True
    except Exception:
        return False


_LOCALHOST_OK = _localhost_reachable()
LO = unittest.skipUnless(_LOCALHOST_OK, "localhost connections unavailable in this sandbox")


def free_port():
    if not _LOCALHOST_OK:
        raise unittest.SkipTest("localhost connections unavailable in this sandbox")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ----------------------------------------------------------------------
# Fake services
# ----------------------------------------------------------------------

class FakeInvokeAIHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        # Metadata endpoint for one image
        if "/api/v1/images/i/" in self.path and self.path.endswith("/metadata"):
            body = json.dumps({
                "positive_prompt": "invokeai harvested prompt",
                "seed": 12345,
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        # Page 0: one image whose path points at a temp-dir PNG
        # Page 1: empty (test stops here)
        query = self.path.split("?")[1] if "?" in self.path else ""
        offset = 0
        for part in query.split("&"):
            if part.startswith("offset="):
                offset = int(part.split("=", 1)[1])
        if offset > 0:
            body = json.dumps({"total": 1, "items": []}).encode()
        else:
            body = json.dumps({
                "total": 1,
                "items": [{
                    "image_name": os.path.basename(os.environ.get("FAKE_INVOKEAI_PATH", "")),
                }],
            }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeStashHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        key = self.headers.get("ApiKey", "")
        if not key.startswith("test-"):
            self.send_response(401)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode())
        except Exception:
            payload = {}
        query = payload.get("query", "")
        variables = payload.get("variables") or {}
        filt = variables.get("filter")
        # Reject queries that do not match the documented contract:
        # pagination via filter {page, per_page}, count aliased as total.
        if not (
            "filter: $filter" in query
            and "total: count" in query
            and isinstance(filt, dict)
            and isinstance(filt.get("page"), int)
            and isinstance(filt.get("per_page"), int)
        ):
            body = json.dumps({"errors": [{"message": "GraphQL validation errors: unknown field 'page' on ImageFilterType / 'total' not found on ImageSearchResult"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        page = filt["page"]
        if page > 1:
            body = json.dumps({
                "data": {"findImages": {"images": [], "total": 1}},
            }).encode()
        else:
            body = json.dumps({
                "data": {"findImages": {
                    "images": [{
                        "id": 77,
                        "files": [{"path": os.environ.get("FAKE_STASH_PATH", "")}],
                    }],
                    "total": 1,
                }},
            }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        # any response (incl. 401) proves the server is listening
        self.send_response(401)
        self.end_headers()


def wait_for_server(port, timeout=5.0):
    import time as _time
    from urllib import request as _urlrequest
    deadline = _time.time() + timeout
    while _time.time() < deadline:
        try:
            with _urlrequest.urlopen(f"http://127.0.0.1:{port}/", timeout=1) as resp:
                return
        except Exception as e:
            # any HTTP response (incl. 401) proves the server is listening
            if isinstance(e, urlerror.HTTPError):
                return
            _time.sleep(0.05)
    raise RuntimeError(f"fake server on port {port} never came up")


def serve_in_thread(handler, port):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server


# ----------------------------------------------------------------------
# Fixtures
# ----------------------------------------------------------------------

class TmpImageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="image-cleanup-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.outdir = Path(tempfile.mkdtemp(prefix="image-cleanup-out-"))
        self.addCleanup(shutil.rmtree, self.outdir, True)

    def write_png(self, name, width=8, height=6, chunks=()):
        p = self.tmp / name
        write_file(p, make_png(width, height, chunks))
        return p

    def run_inventory(self, *args):
        return image_cleanup.inventory([str(a) for a in args])


class TestManifestPNG(TmpImageTest):
    def test_png_with_embedded_prompt(self):
        png = self.write_png("img.png", 8, 6, [make_text_chunk("prompt", comfyui_prompt_json("a red fox", "in snow"))])
        out = self.outdir / "manifest.csv"
        argv = ["--root", str(self.tmp), "--out", str(out)]
        # remove the manifest itself from the root so nothing anomalous happens
        self.run_inventory(*argv)
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["path"], str(png))
        self.assertEqual(len(r["sha256"]), 64)
        self.assertEqual(r["width"], "8")
        self.assertEqual(r["height"], "6")
        self.assertEqual(r["prompt"], "a red fox\nin snow")
        self.assertEqual(r["prompt_source"], "png")
        self.assertEqual(r["source"], "comfyui")
        self.assertEqual(r["sidecar_json"], "")

    def test_png_compressed_itxt_prompt(self):
        png = self.write_png("compressed.png", 7, 5, [make_compressed_itxt_chunk("prompt", comfyui_prompt_json("hello world"))])
        out = self.outdir / "manifest.csv"
        self.run_inventory("--root", self.tmp, "--out", out)
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        self.assertEqual(rows[0]["prompt"], "hello world")
        self.assertEqual(rows[0]["prompt_source"], "png")

    def test_png_raw_fallback_when_graph_unparseable(self):
        png = self.write_png("raw.png", 8, 6, [make_text_chunk("prompt", "just {not json")])
        out = self.outdir / "manifest.csv"
        self.run_inventory("--root", self.tmp, "--out", out)
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        self.assertEqual(rows[0]["prompt"], "just {not json")
        self.assertEqual(rows[0]["prompt_source"], "png-raw")

    def test_jpeg_dimensions(self):
        self.write_file_if_needed = None
        jpg = self.tmp / "photo.jpg"
        write_file(jpg, make_jpeg(4, 3))
        out = self.outdir / "manifest.csv"
        self.run_inventory("--root", self.tmp, "--out", out)
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        self.assertEqual(rows[0]["width"], "4")
        self.assertEqual(rows[0]["height"], "3")

    def test_dims_unknown_for_garbage(self):
        bad = self.tmp / "bad.png"
        write_file(bad, b"not a png at all")
        out = self.outdir / "manifest.csv"
        self.run_inventory("--root", self.tmp, "--out", out)
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        self.assertEqual(rows[0]["width"], "")
        self.assertEqual(rows[0]["height"], "")
        self.assertIn("dims-unknown", rows[0]["notes"])

    def test_sibling_json_entry_match(self):
        png = self.write_png("round-01.png")
        sidecar = self.tmp / "round-01.json"
        write_file(sidecar, json.dumps({
            "rounds": [{
                "round": 1,
                "image": "round-01.png",
                "seed": 42,
                "prompt": "sibling-prompted fox",
                "revised_prompt": "",
            }],
            "best": {"image": "other.png", "prompt": "ignored", "seed": 99},
        }))
        out = self.outdir / "manifest.csv"
        self.run_inventory("--root", self.tmp, "--out", out)
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        r = rows[0]
        self.assertEqual(r["prompt"], "sibling-prompted fox")
        self.assertEqual(r["prompt_source"], "sibling-json")
        self.assertEqual(r["seed"], "42")
        self.assertEqual(r["sidecar_json"], str(sidecar))

    def test_log_json_fallback_match(self):
        # image-prompt-loop writes round-NN.png plus a shared log.json
        png = self.write_png("round-01.png")
        log = self.tmp / "log.json"
        write_file(log, json.dumps({
            "goal": "some goal",
            "rounds": [
                {"round": 1, "seed": 7, "prompt": "round one prompt",
                 "image": "round-01.png", "score": 8},
                {"round": 2, "seed": 8, "prompt": "round two prompt",
                 "image": "round-02.png", "score": 9},
            ],
            "best": {"round": 2, "seed": 8, "prompt": "round two prompt",
                     "image": "round-02.png", "score": 9},
        }))
        out = self.outdir / "manifest.csv"
        self.run_inventory("--root", self.tmp, "--out", out)
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        r = rows[0]
        self.assertEqual(r["prompt"], "round one prompt")
        self.assertEqual(r["seed"], "7")
        self.assertEqual(r["prompt_source"], "sibling-json")
        self.assertEqual(r["sidecar_json"], str(log))

    def test_log_json_fallback_no_match_no_prompt(self):
        png = self.write_png("other.png")
        log = self.tmp / "log.json"
        write_file(log, json.dumps({
            "rounds": [{"round": 1, "seed": 7, "prompt": "round one",
                        "image": "round-01.png", "score": 8}],
        }))
        out = self.outdir / "manifest.csv"
        self.run_inventory("--root", self.tmp, "--out", out)
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        self.assertEqual(rows[0]["prompt"], "")
        self.assertEqual(rows[0]["sidecar_json"], "")

    def test_sibling_json_fallback_last_nonempty(self):
        png = self.write_png("other.png")
        sidecar = self.tmp / "other.json"
        write_file(sidecar, json.dumps({
            "rounds": [
                {"image": "a.png", "prompt": "first"},
                {"image": "b.png", "prompt": "", "revised_prompt": "second revised"},
            ],
        }))
        out = self.outdir / "manifest.csv"
        self.run_inventory("--root", self.tmp, "--out", out)
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        self.assertEqual(rows[0]["prompt"], "second revised")
        self.assertEqual(rows[0]["prompt_source"], "sibling-json")

    def test_symlinked_directory_skipped_and_recorded(self):
        real = self.tmp / "real"
        real.mkdir()
        write_file(real / "img.png", make_png(4, 4))
        link = self.tmp / "linked"
        os.symlink(real, link)
        out = self.outdir / "manifest.csv"
        self.run_inventory("--root", self.tmp, "--out", out)
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        paths = [r["path"] for r in rows]
        self.assertIn(str(real / "img.png"), paths)
        self.assertIn(str(link), paths)  # recorded as a skipped-symlink row
        skipped = [r for r in rows if r["notes"] == "skipped-symlink"]
        self.assertEqual(len(skipped), 1)

    def test_writes_nothing_under_roots(self):
        sub = self.tmp / "a"
        write_file(sub / "img.png", make_png(2, 2))

        def tree_hash():
            h = {}
            for p in sorted(self.tmp.rglob("*")):
                if p.is_file() and p.suffix != ".tmp":
                    h[str(p)] = (p.read_bytes().__len__(), p.stat().st_mtime_ns)
            return h

        before = tree_hash()
        out = self.outdir / "manifest.csv"
        self.run_inventory("--root", self.tmp / "a", "--out", out)
        after = tree_hash()
        self.assertEqual(before, after)

    def test_out_under_root_refused(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_inventory("--root", self.tmp, "--out", self.tmp / "manifest.csv")
        self.assertEqual(cm.exception.code, 3)

    def test_out_symlink_inside_root_pointing_outside_refused(self):
        # --out is a symlink inside the scan root pointing outside it: the
        # symlink target is not what os.rename replaces, the directory entry
        # is, so the parent must be checked against scan roots.
        root = self.tmp / "root"
        root.mkdir()
        write_file(root / "img.png", make_png(2, 2))
        outside = self.tmp / "outside.csv"
        link = root / "manifest.csv"
        os.symlink(outside, link)
        with self.assertRaises(SystemExit) as cm:
            self.run_inventory("--root", root, "--out", link)
        self.assertEqual(cm.exception.code, 3)
        self.assertFalse(outside.exists())

    def test_non_image_file_does_not_dedupe_real_image(self):
        # A preview.txt symlink in the first root pointing at photo.png in a
        # later root must not deduplicate the PNG away before the extension
        # filter runs.
        root_a = self.tmp / "a"
        root_b = self.tmp / "b"
        root_b.mkdir(parents=True)
        root_a.mkdir()
        photo = root_b / "photo.png"
        write_file(photo, make_png(2, 2))
        os.symlink(photo, root_a / "preview.txt")
        out = self.outdir / "manifest.csv"
        self.run_inventory("--root", root_a, "--root", root_b, "--out", out)
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        paths = [r["path"] for r in rows]
        self.assertIn(str(photo), paths)
        self.assertFalse(any(p.endswith(".txt") for p in paths))

    def test_relative_root_made_absolute(self):
        import os as _os
        img = self.write_png("img.png")
        cwd = _os.getcwd()
        try:
            _os.chdir(self.tmp)
            out = self.outdir / "manifest.csv"
            self.run_inventory("--root", ".", "--out", out)
        finally:
            _os.chdir(cwd)
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        self.assertEqual(rows[0]["path"], str(img))

    def test_overlapping_roots_dedupe(self):
        sub = self.tmp / "sub"
        sub.mkdir()
        write_file(sub / "img.png", make_png(4, 4))
        write_file(self.tmp / "top.png", make_png(4, 4))
        out = self.outdir / "manifest.csv"
        self.run_inventory("--root", self.tmp, "--root", self.tmp / "sub", "--root", self.tmp, "--out", out)
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        paths = [r["path"] for r in rows]
        self.assertEqual(len(paths), 2)
        self.assertEqual(len(set(paths)), 2)

    def test_out_written_via_temp_rename(self):
        self.write_png("img.png")
        out = self.outdir / "manifest.csv"
        self.run_inventory("--root", self.tmp, "--out", out)
        # temp files cleaned up
        leftovers = [p for p in self.outdir.iterdir() if p.name.startswith(".image-cleanup-")]
        self.assertEqual(leftovers, [])


class TestManifestInvokeAI(TmpImageTest):
    @LO
    def test_invokeai_annotation(self):
        png = self.write_png("img.png", 4, 4, [make_text_chunk("prompt", comfyui_prompt_json("from png"))])
        port = free_port()
        server = serve_in_thread(FakeInvokeAIHandler, port)
        wait_for_server(port)
        self.addCleanup(server.shutdown)
        os.environ["FAKE_INVOKEAI_PATH"] = str(png)
        out = self.outdir / "manifest.csv"
        try:
            self.run_inventory("--root", self.tmp, "--out", out, "--invokeai-url", f"http://127.0.0.1:{port}")
        finally:
            os.environ.pop("FAKE_INVOKEAI_PATH", None)
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        r = rows[0]
        self.assertEqual(r["invokeai_id"], "img.png")
        self.assertEqual(r["prompt"], "invokeai harvested prompt")
        self.assertEqual(r["prompt_source"], "invokeai-api")
        self.assertEqual(r["seed"], "12345")
        self.assertEqual(r["source"], "invokeai")

    def test_invokeai_failure_continues(self):
        self.write_png("img.png", 4, 4)
        port = free_port()  # nothing listening
        out = self.outdir / "manifest.csv"
        # exits normally, exit code 0 (no SystemExit from the run)
        self.run_inventory("--root", self.tmp, "--out", out, "--invokeai-url", f"http://127.0.0.1:{port}")
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        self.assertEqual(rows[0]["invokeai_id"], "")
        self.assertEqual(rows[0]["prompt"], "")


class TestManifestStash(TmpImageTest):
    @LO
    def test_stash_annotation(self):
        png = self.write_png("img.png", 4, 4)
        port = free_port()
        server = serve_in_thread(FakeStashHandler, port)
        wait_for_server(port)
        self.addCleanup(server.shutdown)
        os.environ["FAKE_STASH_PATH"] = str(png)
        os.environ["IMAGE_CLEANUP_TEST_KEY"] = "test-key"
        self.addCleanup(os.environ.pop, "IMAGE_CLEANUP_TEST_KEY", None)
        out = self.outdir / "manifest.csv"
        try:
            self.run_inventory("--root", self.tmp, "--out", out,
                               "--stash-url", f"http://127.0.0.1:{port}",
                               "--stash-api-key-env", "IMAGE_CLEANUP_TEST_KEY")
        finally:
            os.environ.pop("FAKE_STASH_PATH", None)
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        r = rows[0]
        self.assertEqual(r["stash_id"], "77")
        self.assertEqual(r["source"], "stash")

    @LO
    def test_stash_fake_rejects_invalid_query(self):
        # The fake must enforce the documented contract: pagination via
        # filter {page, per_page}, count aliased as total. The old query shape
        # (page/perPage variables, bare total) must be rejected.
        port = free_port()
        server = serve_in_thread(FakeStashHandler, port)
        wait_for_server(port)
        self.addCleanup(server.shutdown)
        import urllib.request as _req
        payload = json.dumps({
            "query": "query PullImages($page: Int, $perPage: Int) { findImages(page: $page, perPage: $perPage) { images { id files { path } } total } }",
            "variables": {"page": 1, "perPage": 50},
        }).encode()
        req = _req.Request(f"http://127.0.0.1:{port}/graphql", data=payload,
                           headers={"ApiKey": "test-key", "Content-Type": "application/json"})
        with _req.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read().decode())
        self.assertIn("errors", body)

    def test_stash_failure_continues(self):
        self.write_png("img.png", 4, 4)
        port = free_port()
        out = self.outdir / "manifest.csv"
        self.run_inventory("--root", self.tmp, "--out", out,
                           "--stash-url", f"http://127.0.0.1:{port}",
                           "--stash-api-key-env", "IMAGE_CLEANUP_TEST_KEY")
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        self.assertEqual(rows[0]["stash_id"], "")

    def test_stash_missing_key_continues(self):
        port = free_port()
        self.write_png("img.png", 4, 4)
        out = self.outdir / "manifest.csv"
        import os as _os
        _os.environ.pop("DEFINITELY_UNSET_KEY_VAR", None)
        self.run_inventory("--root", self.tmp, "--out", out,
                           "--stash-url", f"http://127.0.0.1:{port}",
                           "--stash-api-key-env", "DEFINITELY_UNSET_KEY_VAR")
        import csv as _csv
        with open(out, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        self.assertEqual(rows[0]["stash_id"], "")


class FakeManifestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="image-cleanup-review-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def write_manifest(self, rows):
        out = self.tmp / "manifest.csv"
        out.parent.mkdir(parents=True, exist_ok=True)
        import csv as _csv
        with open(out, "w", newline="", encoding="utf-8") as fh:
            writer = _csv.DictWriter(fh, fieldnames=image_cleanup.CSV_COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
        return out

    def row(self, path, prompt="", seed="", source="comfyui", sha="ab", notes="", prompt_source="png", invokeai_id="", stash_id=""):
        return {
            "path": str(path), "sha256": sha, "size_bytes": "1", "mtime_utc": "2026-12-19T00:00:00+00:00",
            "width": "4", "height": "4", "seed": seed, "source": source, "prompt": prompt,
            "prompt_source": prompt_source, "sidecar_json": "", "invokeai_id": invokeai_id,
            "stash_id": stash_id, "notes": notes,
        }


class TestReviewGrouping(FakeManifestTest):
    def test_matched_first_then_size_then_name(self):
        img = self.tmp / "img.png"
        img.write_bytes(b"x")
        rows = [
            self.row(img, "red fox", "1", source="comfyui"),
            self.row(img, "red fox", "1", "comfyui", "ab"),
            self.row(img, "blue bear", "2", "comfyui"),
            self.row(img, "yellow duck", "3", "comfyui"),
        ]
        terms = self.tmp / "terms.txt"
        terms.write_text("fox\n", encoding="utf-8")
        self.write_manifest(rows)
        out = self.tmp / "review.html"
        image_cleanup.review(["--manifest", str(self.tmp / "manifest.csv"), "--out", str(out), "--terms", str(terms)])
        self.assertTrue(out.is_file())
        html = out.read_text(encoding="utf-8")
        # matched family ("red fox", 2 rows) before unmatched families, then size desc, then name
        idx_fox = html.index("red fox")
        idx_bear = html.index("blue bear")
        idx_duck = html.index("yellow duck")
        self.assertLess(idx_fox, idx_bear)
        self.assertLess(idx_bear, idx_duck)

    def test_grouping_real(self):
        img = self.tmp / "img.png"
        img.write_bytes(b"x")
        self.write_manifest([
            self.row(img, "red fox", "1", "comfyui"),
            self.row(img, "red  fox", "2", "comfyui"),   # same normalized family
            self.row(img, "blue bear", "1", "comfyui"),
            self.row(img, "", "", "unknown"),
            self.row(img, "red fox matches terms", "1", "comfyui"),
        ])
        terms = self.tmp / "terms.txt"
        terms.write_text("fox\n# comment\n\n", encoding="utf-8")
        out = self.tmp / "review.html"
        image_cleanup.review(["--manifest", str(self.tmp / "manifest.csv"), "--out", str(out), "--terms", str(terms)])
        html = out.read_text(encoding="utf-8")
        self.assertIn("red fox", html)  # case-insensitive normalized family
        self.assertIn("matched", html)
        # matched family sorts before unmatched
        idx_fox = html.index("red fox")
        idx_bear = html.index("blue bear")
        self.assertLess(idx_fox, idx_bear)
        self.assertIn("no seed", html)
        self.assertIn("file://", html)

    def test_out_aliases_input_refused(self):
        img = self.tmp / "img.png"
        img.write_bytes(b"x")
        self.write_manifest([self.row(img, "red fox", "1", "comfyui")])
        terms = self.tmp / "terms.txt"
        terms.write_text("fox\n", encoding="utf-8")
        # out = the manifest itself
        with self.assertRaises(SystemExit) as cm:
            image_cleanup.review(["--manifest", str(self.tmp / "manifest.csv"),
                                  "--out", str(self.tmp / "manifest.csv"),
                                  "--terms", str(terms)])
        self.assertEqual(cm.exception.code, 3)
        # out = a listed image
        with self.assertRaises(SystemExit) as cm:
            image_cleanup.review(["--manifest", str(self.tmp / "manifest.csv"),
                                  "--out", str(img),
                                  "--terms", str(terms)])
        self.assertEqual(cm.exception.code, 3)
        # out = the terms file
        with self.assertRaises(SystemExit) as cm:
            image_cleanup.review(["--manifest", str(self.tmp / "manifest.csv"),
                                  "--out", str(terms),
                                  "--terms", str(terms)])
        self.assertEqual(cm.exception.code, 3)

    def test_filtered_paths_escaped_in_terms(self):
        img = self.tmp / "img.png"
        img.write_bytes(b"x")
        self.write_manifest([self.row(img, "red fox", "1", "comfyui")])
        terms = self.tmp / "terms.txt"
        terms.write_text("<script>alert(1)</script>\n", encoding="utf-8")
        out = self.tmp / "review.html"
        image_cleanup.review(["--manifest", str(self.tmp / "manifest.csv"), "--out", str(out), "--terms", str(terms)])
        html = out.read_text(encoding="utf-8")
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_script_like_prompt_stays_inert_in_data_block(self):
        # A prompt containing '<!--<script>' must not escape the script block;
        # every '<' is embedded as a JSON unicode escape.
        img = self.tmp / "img.png"
        img.write_bytes(b"x")
        prompt = "<!--<script>alert(1)</script>-->"
        self.write_manifest([self.row(img, prompt, "1", "comfyui")])
        terms = self.tmp / "terms.txt"
        terms.write_text("fox\n", encoding="utf-8")
        out = self.tmp / "review.html"
        image_cleanup.review(["--manifest", str(self.tmp / "manifest.csv"), "--out", str(out), "--terms", str(terms)])
        html = out.read_text(encoding="utf-8")
        marker = '<script id="data" type="application/json">'
        start = html.index(marker) + len(marker)
        end = html.index("</script>", start)
        data_block = html[start:end]
        self.assertNotIn("<!--<script>", data_block)
        self.assertNotIn("<", data_block)
        data = json.loads(data_block)
        flat = [r for fam in data for g in fam["groups"] for r in g["rows"]]
        self.assertEqual(flat[0]["prompt"], prompt)

    def test_terms_missing_file_fails_closed(self):
        img = self.tmp / "img.png"
        img.write_bytes(b"x")
        self.write_manifest([self.row(img, "prompt", "1")])
        with self.assertRaises(SystemExit) as cm:
            image_cleanup.review(["--manifest", str(self.tmp / "manifest.csv"),
                                  "--out", str(self.tmp / "review.html"),
                                  "--terms", str(self.tmp / "nope.txt")])
        self.assertEqual(cm.exception.code, 2)
        self.assertFalse((self.tmp / "review.html").exists())

    def test_terms_empty_fails_closed(self):
        img = self.tmp / "img.png"
        img.write_bytes(b"x")
        self.write_manifest([self.row(img, "prompt", "1")])
        terms = self.tmp / "terms.txt"
        terms.write_text("# only comments\n\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as cm:
            image_cleanup.review(["--manifest", str(self.tmp / "manifest.csv"),
                                  "--out", str(self.tmp / "review.html"),
                                  "--terms", str(terms)])
        self.assertEqual(cm.exception.code, 2)
        self.assertFalse((self.tmp / "review.html").exists())

    def test_export_jsonl_format_and_selection_data(self):
        img = self.tmp / "img.png"
        img.write_bytes(b"x")
        rows = [
            self.row(img, "red fox", "1", "comfyui", sha="aa"),
            self.row(img, "red fox", "2", "invokeai", sha="bb", prompt_source="invokeai-api", invokeai_id="7"),
            self.row(img, "blue bear", "1", "stash", sha="cc", prompt_source="sibling-json", stash_id="9"),
        ]
        self.write_manifest(rows)
        terms = self.tmp / "terms.txt"
        terms.write_text("fox\n", encoding="utf-8")
        out = self.tmp / "review.html"
        image_cleanup.review(["--manifest", str(self.tmp / "manifest.csv"), "--out", str(out), "--terms", str(terms)])
        html = out.read_text(encoding="utf-8")

        # extract embedded data JSON
        marker = '<script id="data" type="application/json">'
        start = html.index(marker) + len(marker)
        end = html.index("</script>", start)
        data = json.loads(html[start:end])

        # every row's data is present and complete for export
        flat = [r for fam in data for g in fam["groups"] for r in g["rows"]]
        self.assertEqual(len(flat), 3)
        by_source = {r["source"]: r for r in flat}
        self.assertEqual(by_source["invokeai"]["id"], 7)
        self.assertEqual(by_source["stash"]["stash_id"], 9)
        self.assertEqual(by_source["comfyui"]["id"], None)
        # echo the export format: exact field order, one object per line
        lines = []
        for r in flat:
            source = r["source"]
            if source not in ("comfyui", "invokeai", "stash"):
                continue
            lines.append(json.dumps({"path": r["abs"], "sha256": r["sha256"],
                                     "source": source,
                                     "id": r["id"] if r["id"] is not None else r["stash_id"],
                                     "action": "delete"}))
        body = "\n".join(lines) + "\n"
        parsed = [json.loads(line) for line in body.splitlines()]
        self.assertEqual(list(parsed[0].keys()), ["path", "sha256", "source", "id", "action"])
        self.assertEqual([p["action"] for p in parsed], ["delete"] * 3)

    @LO
    def test_serve_confinement(self):
        img = self.tmp / "img.png"
        img.write_bytes(b"png\x00")
        self.write_manifest([self.row(img, "red fox", "1", "comfyui")])
        terms = self.tmp / "terms.txt"
        terms.write_text("fox\n", encoding="utf-8")
        out = self.tmp / "review.html"
        port = free_port()

        done = threading.Event()
        thread = threading.Thread(target=image_cleanup._serve_page, args=(str(out), [str(img)], port), daemon=True)
        # write the html first so serve works
        image_cleanup.review(["--manifest", str(self.tmp / "manifest.csv"), "--out", str(out), "--terms", str(terms)])
        thread.start()
        try:
            time_deadline = 5
            import time as _time
            started = _time.time()
            conn = None
            while _time.time() - started < time_deadline:
                try:
                    conn = HTTPConnection("127.0.0.1", port, timeout=2)
                    conn.request("GET", "/")
                    resp = conn.getresponse()
                    break
                except Exception:
                    _time.sleep(0.1)
            self.assertIsNotNone(conn)
            self.assertEqual(resp.status, 200)
            body = resp.read().decode()
            self.assertIn("image-cleanup review", body)

            conn2 = HTTPConnection("127.0.0.1", port, timeout=2)
            conn2.request("GET", "/file/0")
            resp2 = conn2.getresponse()
            self.assertEqual(resp2.status, 200)
            self.assertEqual(resp2.read(), b"png\x00")

            conn3 = HTTPConnection("127.0.0.1", port, timeout=2)
            conn3.request("GET", "/file/99")
            self.assertEqual(conn3.getresponse().status, 404)

            conn4 = HTTPConnection("127.0.0.1", port, timeout=2)
            conn4.request("GET", "/")
            self.assertEqual(conn4.getresponse().status, 200)

            conn5 = HTTPConnection("127.0.0.1", port, timeout=2)
            conn5.request("GET", "/etc/passwd")
            self.assertEqual(conn5.getresponse().status, 404)
        finally:
            done.set()

    def test_review_exit_codes(self):
        img = self.tmp / "img.png"
        img.write_bytes(b"x")
        self.write_manifest([self.row(img, "prompt", "1")])
        terms = self.tmp / "terms.txt"
        terms.write_text("prompt\n", encoding="utf-8")
        out = self.tmp / "review.html"
        # missing manifest -> 2
        with self.assertRaises(SystemExit) as cm:
            image_cleanup.review(["--manifest", str(self.tmp / "nope.csv"), "--out", str(out), "--terms", str(terms)])
        self.assertEqual(cm.exception.code, 2)
        # out dir missing -> 3
        with self.assertRaises(SystemExit) as cm:
            image_cleanup.review(["--manifest", str(self.tmp / "manifest.csv"), "--out", str(self.tmp / "nope" / "review.html"), "--terms", str(terms)])
        self.assertEqual(cm.exception.code, 3)


# ----------------------------------------------------------------------
# delete subcommand
# ----------------------------------------------------------------------

import contextlib
import hashlib
from io import StringIO


def recorded_paths(stdout_text):
    lines = [json.loads(l) for l in stdout_text.splitlines() if l.strip()]
    return lines


def run_delete_capture(args, expect_code=0):
    out, err = StringIO(), StringIO()
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            image_cleanup.delete(args)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 0
    return code, out.getvalue(), err.getvalue()


class RecordingStashDeleteHandler(http.server.BaseHTTPRequestHandler):
    calls = []
    ok = True

    def log_message(self, *a):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode())
        except Exception:
            payload = {}
        type(self).calls.append(("POST", self.path, payload))
        if self.headers.get("ApiKey", "").startswith("test-") and self.ok:
            body = json.dumps({"data": {"imageDestroy": True}}).encode()
            self.send_response(200)
        else:
            body = json.dumps({"errors": [{"message": "denied"}]}).encode()
            self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.send_response(401)
        self.end_headers()


class RecordingInvokeAIDeleteHandler(http.server.BaseHTTPRequestHandler):
    calls = []
    ok = True
    empty = False  # no body, 204 status — the regression case

    def log_message(self, *a):
        pass

    def do_DELETE(self):
        type(self).calls.append(("DELETE", self.path, None))
        if self.empty:
            # 204 No Content without a body at all; the client must treat
            # this as a successful delete, not a JSON parse failure.
            self.send_response(204)
            self.end_headers()
            return
        if self.ok:
            body = b"{}"
            self.send_response(200)
        else:
            body = b'{"detail": "boom"}'
            self.send_response(500)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeDeleteResponse:
    """urlopen contract for a response with a status and an (optional) body."""

    def __init__(self, status, body=b""):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestInvokeAIDeleteResponse(unittest.TestCase):
    """Unit-level coverage of the DELETE status/result mapping, no network.

    The committed loopback tests skip in sandboxes; this verifies the same
    contract against the exact fake an empty 204 response behaves as.
    """

    def test_empty_204_counts_as_success(self):
        with mock.patch("image_cleanup.urlrequest.urlopen",
                        new=lambda *a, **kw: FakeDeleteResponse(204)):
            ok, detail = image_cleanup._invokeai_delete("http://127.0.0.1:1", "token", "img.png")
        self.assertTrue(ok)
        self.assertEqual(detail, "")

    def test_http_error_counts_as_failure(self):
        def boom(*a, **kw):
            raise urlerror.HTTPError("http://127.0.0.1:1", 500, "boom", None, None)

        with mock.patch("image_cleanup.urlrequest.urlopen", new=boom):
            ok, _detail = image_cleanup._invokeai_delete("http://127.0.0.1:1", "token", "img.png")
        self.assertFalse(ok)


class DeleteTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="image-cleanup-del-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.list_file = self.tmp / "delete-list.jsonl"

    def write_list(self, entries):
        body = "\n".join(json.dumps(e) for e in entries)
        self.list_file.write_text(body + ("\n" if entries else ""), encoding="utf-8")
        return self.list_file

    def write_image(self, name="img.png", content=b"\x89PNG fake"):
        p = self.tmp / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        return p

    def entry_for(self, path, source="comfyui", sha256=None, ident=None, action="delete"):
        sha = sha256 if sha256 is not None else ""
        if sha256 is None and Path(path).is_file():
            sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        return {"path": str(path), "sha256": sha, "source": source, "id": ident, "action": action}

    def set_env(self, key, value):
        old = os.environ.get(key)
        os.environ[key] = value

        def restore():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old

        self.addCleanup(restore)

    def run_delete(self, *args):
        return run_delete_capture([str(a) for a in args])


class TestDeleteValidation(DeleteTestBase):
    def test_unknown_action_refused(self):
        img = self.write_image()
        self.write_list([self.entry_for(img, action="keep")])
        code, _, err = self.run_delete("--list", self.list_file, "--root", self.tmp)
        self.assertEqual(code, 2)
        self.assertTrue(img.exists())

    def test_non_delete_action_refused(self):
        img = self.write_image()
        self.write_list([self.entry_for(img, action="move")])
        code, _, err = self.run_delete("--list", self.list_file, "--root", self.tmp)
        self.assertEqual(code, 2)
        self.assertTrue(img.exists())

    def test_path_outside_root_refused(self):
        with tempfile.TemporaryDirectory(prefix="image-cleanup-other-") as other:
            img = Path(other) / "img.png"
            img.write_bytes(b"x")
            self.write_list([self.entry_for(img)])
            code, _, err = self.run_delete("--list", self.list_file, "--root", self.tmp)
            self.assertEqual(code, 2)
            self.assertTrue(img.exists())

    def test_symlink_entry_refused(self):
        real = self.write_image("real.png")
        link = self.tmp / "link.png"
        os.symlink(real, link)
        self.write_list([self.entry_for(link)])
        code, _, err = self.run_delete("--list", self.list_file, "--root", self.tmp)
        self.assertEqual(code, 2)
        self.assertTrue(real.exists())

    def test_symlinked_root_accepted(self):
        link = self.tmp / "link"
        os.symlink(self.tmp, link)
        img = self.write_image("real.png")
        self.write_list([self.entry_for(img)])
        code, _, _ = self.run_delete("--list", self.list_file, "--root", link)
        self.assertEqual(code, 0)
        self.assertTrue(img.exists())

    def test_symlink_escape_refused(self):
        with tempfile.TemporaryDirectory(prefix="image-cleanup-esc-") as outside:
            real = Path(outside) / "img.png"
            real.write_bytes(b"x")
            os.symlink(outside, self.tmp / "sub")
            self.write_list([self.entry_for(self.tmp / "sub" / "img.png")])
            code, _, err = self.run_delete("--list", self.list_file, "--root", self.tmp)
            self.assertEqual(code, 2)
            self.assertTrue(real.exists())

    def test_directory_entry_refused(self):
        sub = self.tmp / "sub"
        sub.mkdir()
        self.write_list([self.entry_for(sub)])
        code, _, err = self.run_delete("--list", self.list_file, "--root", self.tmp)
        self.assertEqual(code, 2)
        self.assertTrue(sub.is_dir())

    def test_missing_root_refused(self):
        img = self.write_image()
        self.write_list([self.entry_for(img)])
        code, _, err = self.run_delete("--list", self.list_file, "--root", self.tmp / "nope")
        self.assertEqual(code, 2)
        self.assertTrue(img.exists())

    def test_missing_list_refused(self):
        code, _, err = self.run_delete("--list", self.tmp / "nope.jsonl", "--root", self.tmp)
        self.assertEqual(code, 2)

    def test_malformed_json_refused(self):
        self.list_file.write_text("not json\n", encoding="utf-8")
        code, _, err = self.run_delete("--list", self.list_file, "--root", self.tmp)
        self.assertEqual(code, 2)

    def test_missing_required_field_refused(self):
        self.write_list([{"source": "comfyui", "action": "delete"}])
        code, _, err = self.run_delete("--list", self.list_file, "--root", self.tmp)
        self.assertEqual(code, 2)

    def test_non_absolute_path_refused(self):
        img = self.write_image()
        self.write_list([self.entry_for("img.png")])
        code, _, err = self.run_delete("--list", self.list_file, "--root", self.tmp)
        self.assertEqual(code, 2)
        self.assertTrue(img.exists())

    def test_id_of_wrong_type_refused(self):
        img = self.write_image()
        self.write_list([self.entry_for(img, ident=True)])
        code, _, err = self.run_delete("--list", self.list_file, "--root", self.tmp)
        self.assertEqual(code, 2)
        self.assertTrue(img.exists())


class TestDeleteLocal(DeleteTestBase):
    def test_dry_run_leaves_everything(self):
        img = self.write_image()
        img.with_suffix(".json").write_text('{"prompt": "x"}', encoding="utf-8")
        self.write_list([self.entry_for(img)])
        code, stdout, stderr = self.run_delete("--list", self.list_file, "--root", self.tmp)
        self.assertEqual(code, 0)
        self.assertTrue(img.exists())
        self.assertTrue(img.with_suffix(".json").exists())
        self.assertIn("would-delete", stdout)
        self.assertIn("deleted 0", stderr)
        self.assertIn("would-delete 1", stderr)
        lines = recorded_paths(stdout)
        self.assertEqual(lines[0]["action"], "would-delete")
        self.assertEqual(lines[0]["result"], "planned")

    def test_apply_deletes_file_and_sidecar(self):
        img = self.write_image()
        sidecar = img.with_suffix(".json")
        sidecar.write_text('{"prompt": "x"}', encoding="utf-8")
        sha = hashlib.sha256(img.read_bytes()).hexdigest()
        self.write_list([self.entry_for(img, sha256=sha)])
        code, stdout, stderr = self.run_delete("--list", self.list_file, "--root", self.tmp, "--apply")
        self.assertEqual(code, 0)
        self.assertFalse(img.exists())
        self.assertFalse(sidecar.exists())
        lines = recorded_paths(stdout)
        self.assertEqual(lines[0]["action"], "delete")
        self.assertEqual(lines[0]["sha256"], sha)
        self.assertEqual(lines[0]["path"], str(img))
        self.assertTrue(lines[0]["ts_utc"])
        self.assertIn("deleted 1", stderr)

    def test_keep_prompts_keeps_sidecar(self):
        img = self.write_image()
        sidecar = img.with_suffix(".json")
        sidecar.write_text('{"prompt": "x"}', encoding="utf-8")
        self.write_list([self.entry_for(img)])
        code, stdout, _ = self.run_delete("--list", self.list_file, "--root", self.tmp, "--apply", "--keep-prompts")
        self.assertEqual(code, 0)
        self.assertFalse(img.exists())
        self.assertTrue(sidecar.exists())

    def test_symlink_sidecar_never_deleted(self):
        img = self.write_image()
        outside = Path(tempfile.mkdtemp(prefix="image-cleanup-sidecar-"))
        self.addCleanup(shutil.rmtree, outside, True)
        target = outside / "target.json"
        target.write_text("{}", encoding="utf-8")
        sidecar = img.with_suffix(".json")
        os.symlink(target, sidecar)
        self.write_list([self.entry_for(img)])
        code, _, _ = self.run_delete("--list", self.list_file, "--root", self.tmp, "--apply")
        self.assertEqual(code, 0)
        self.assertFalse(img.exists())
        self.assertTrue(target.exists())
        self.assertTrue(sidecar.exists())

    def test_sha_mismatch_skips_and_fails(self):
        img = self.write_image()
        entry = self.entry_for(img, sha256="0" * 64)
        self.write_list([entry])
        code, stdout, _ = self.run_delete("--list", self.list_file, "--root", self.tmp, "--apply")
        self.assertEqual(code, 1)
        self.assertTrue(img.exists())
        lines = recorded_paths(stdout)
        self.assertEqual(lines[0]["action"], "error")
        self.assertEqual(lines[0]["result"], "sha256 mismatch")

    def test_sha_mismatch_in_dry_run_fails(self):
        img = self.write_image()
        self.write_list([self.entry_for(img, sha256="0" * 64)])
        code, stdout, _ = self.run_delete("--list", self.list_file, "--root", self.tmp)
        self.assertEqual(code, 1)
        self.assertTrue(img.exists())

    def test_duplicates_skip(self):
        img = self.write_image()
        sha = hashlib.sha256(img.read_bytes()).hexdigest()
        entry = self.entry_for(img, sha256=sha)
        self.write_list([entry, entry])
        code, stdout, _ = self.run_delete("--list", self.list_file, "--root", self.tmp, "--apply")
        self.assertEqual(code, 0)
        self.assertFalse(img.exists())
        lines = recorded_paths(stdout)
        self.assertEqual([l["action"] for l in lines], ["delete", "skip"])
        self.assertEqual(lines[1]["result"], "duplicate path")

    def test_missing_comfyui_file_skips(self):
        missing = self.tmp / "nope.png"
        self.write_list([self.entry_for(missing)])
        code, stdout, _ = self.run_delete("--list", self.list_file, "--root", self.tmp, "--apply")
        self.assertEqual(code, 0)
        lines = recorded_paths(stdout)
        self.assertEqual(lines[0]["action"], "skip")
        self.assertEqual(lines[0]["result"], "missing file")

    def test_log_file_appended_and_not_overwritten(self):
        img = self.write_image()
        log = self.tmp / "run.jsonl"
        self.write_list([self.entry_for(img)])
        code, _, _ = self.run_delete("--list", self.list_file, "--root", self.tmp, "--apply", "--log", log)
        self.assertEqual(code, 0)
        first = log.read_text(encoding="utf-8")
        self.assertEqual(len(first.splitlines()), 1)
        # second run appends instead of overwriting
        img2 = self.write_image("img2.png")
        self.write_list([self.entry_for(img2)])
        code, _, _ = self.run_delete("--list", self.list_file, "--root", self.tmp, "--apply", "--log", log)
        self.assertEqual(code, 0)
        self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), 2)

    def test_log_refused_as_listed_image(self):
        img = self.write_image()
        self.write_list([self.entry_for(img)])
        code, _, err = self.run_delete("--list", self.list_file, "--root", self.tmp, "--log", img)
        self.assertEqual(code, 2)
        self.assertTrue(img.exists())

    def test_log_refused_as_list_file(self):
        img = self.write_image()
        self.write_list([self.entry_for(img)])
        code, _, err = self.run_delete("--list", self.list_file, "--root", self.tmp, "--log", self.list_file)
        self.assertEqual(code, 2)

    def test_log_hardlinked_to_list_file_refused(self):
        img = self.write_image()
        self.write_list([self.entry_for(img)])
        log = self.tmp / "run.jsonl"
        os.link(self.list_file, log)
        original = self.list_file.read_bytes()
        code, _, _ = self.run_delete("--list", self.list_file, "--root", self.tmp, "--log", log)
        self.assertEqual(code, 2)
        self.assertEqual(self.list_file.read_bytes(), original)

    def test_log_hardlinked_to_listed_image_refused(self):
        img = self.write_image()
        self.write_list([self.entry_for(img)])
        log = self.tmp / "run.jsonl"
        os.link(img, log)
        before = img.read_bytes()
        # dry run is not safe either: the guard must refuse before writing
        code, _, _ = self.run_delete("--list", self.list_file, "--root", self.tmp, "--log", log)
        self.assertEqual(code, 2)
        self.assertEqual(img.read_bytes(), before)
        self.assertTrue(img.exists())

    def test_parent_directory_swapped_after_validation_fails_closed(self):
        # root/sub/img.png validates against a real parent; the parent is then
        # replaced by a symlink pointing at a directory outside the root with
        # a victim file, and the list entry's hash is the victim's own hash
        # (the attacker controls the swap and the victim). Hashing and the
        # unlink must anchor to the validated path and refuse.
        root = self.tmp / "root"
        sub = root / "sub"
        sub.mkdir(parents=True)
        img = sub / "img.png"
        img.write_bytes(b"\x89PNG reviewed file")
        with tempfile.TemporaryDirectory(prefix="image-cleanup-victim-") as outside:
            victim = Path(outside) / "img.png"
            victim.write_bytes(b"victim content")
            victim_sha = hashlib.sha256(b"victim content").hexdigest()
            self.write_list([self.entry_for(img, sha256=victim_sha)])
            original_check = image_cleanup._check_entry_paths
            fired = []

            def check_then_swap(entries, roots):
                valid = original_check(entries, roots)
                if not fired:
                    fired.append(True)
                    os.rename(str(sub), str(root / "sub.moved"))
                    os.symlink(outside, str(sub))
                return valid

            image_cleanup._check_entry_paths = check_then_swap
            try:
                code, stdout, _stderr = self.run_delete(
                    "--list", self.list_file, "--root", root, "--apply")
            finally:
                image_cleanup._check_entry_paths = original_check

            self.assertEqual(code, 1)
            self.assertTrue(victim.exists(), "symlink-swap must not delete the victim outside the root")
            self.assertTrue((root / "sub.moved" / "img.png").exists(), "reviewed file must survive")
            lines = recorded_paths(stdout)
            self.assertEqual(lines[0]["action"], "error")

    def test_apply_deletes_file_under_symlinked_parent(self):
        # A symlinked parent resolving inside the root is valid and must still delete.
        real_dir = self.tmp / "real-dir"
        real_dir.mkdir()
        img = real_dir / "img.png"
        img.write_bytes(b"\x89PNG fake")
        (self.tmp / "linked-dir").symlink_to(real_dir)
        self.write_list([self.entry_for(self.tmp / "linked-dir" / "img.png")])
        code, stdout, _stderr = self.run_delete("--list", self.list_file, "--root", self.tmp, "--apply")
        self.assertEqual(code, 0)
        self.assertFalse(img.exists())

    def test_apply_deletes_sidecar_by_anchored_name(self):
        # The sidecar unlink must target the sidecar next to the reviewed file,
        # not a mutable path: both are deleted through the anchored descriptor.
        img = self.write_image()
        sidecar = Path(str(img).removesuffix(".png") + ".json")
        sidecar.write_text("{}", encoding="utf-8")
        self.write_list([self.entry_for(img)])
        code, _, _ = self.run_delete("--list", self.list_file, "--root", self.tmp, "--apply")
        self.assertEqual(code, 0)
        self.assertFalse(img.exists())
        self.assertFalse(sidecar.exists())


@LO
class TestDeleteStash(DeleteTestBase):
    def setUp(self):
        super().setUp()
        RecordingStashDeleteHandler.calls = []
        RecordingStashDeleteHandler.ok = True
        port = free_port()
        server = serve_in_thread(RecordingStashDeleteHandler, port)
        wait_for_server(port)
        self.addCleanup(server.shutdown)
        self.set_env("STASH_URL", f"http://127.0.0.1:{port}")
        self.set_env("STASH_API_KEY", "test-key")

    def run_stash(self, *args, expect_code=0):
        return run_delete_capture(["--list", str(self.list_file), "--root", str(self.tmp), *args])

    def test_apply_deletes_via_stash_and_leaves_file(self):
        img = self.write_image()
        self.write_list([self.entry_for(img, source="stash", ident=77)])
        code, stdout, stderr = self.run_stash("--apply")
        self.assertEqual(code, 0)
        # the API owns the file; it is never unlinked locally
        self.assertTrue(img.exists())
        self.assertEqual(len(RecordingStashDeleteHandler.calls), 1)
        method, path, payload = RecordingStashDeleteHandler.calls[0]
        self.assertEqual(method, "POST")
        self.assertIn("imageDestroy", payload["query"])
        self.assertEqual(payload["variables"]["input"]["id"], "77")
        self.assertTrue(payload["variables"]["input"]["delete_file"])
        self.assertTrue(payload["variables"]["input"]["delete_generated"])
        lines = recorded_paths(stdout)
        self.assertEqual(lines[0]["action"], "delete")

    def test_dry_run_issues_no_api_call(self):
        img = self.write_image()
        self.write_list([self.entry_for(img, source="stash", ident=77)])
        code, stdout, _ = self.run_stash()
        self.assertEqual(code, 0)
        self.assertEqual(RecordingStashDeleteHandler.calls, [])
        self.assertTrue(img.exists())
        lines = recorded_paths(stdout)
        self.assertEqual(lines[0]["action"], "would-delete")

    def test_api_failure_leaves_file_and_exits_1(self):
        RecordingStashDeleteHandler.ok = False
        img = self.write_image()
        self.write_list([self.entry_for(img, source="stash", ident=77)])
        code, stdout, _ = self.run_stash("--apply")
        self.assertEqual(code, 1)
        self.assertTrue(img.exists())
        lines = recorded_paths(stdout)
        self.assertEqual(lines[0]["action"], "error")

    def test_missing_file_with_id_calls_api(self):
        missing = self.tmp / "nope.png"
        self.write_list([self.entry_for(missing, source="stash", ident=77)])
        code, stdout, _ = self.run_stash("--apply")
        self.assertEqual(code, 0)
        self.assertEqual(len(RecordingStashDeleteHandler.calls), 1)
        lines = recorded_paths(stdout)
        self.assertEqual(lines[0]["action"], "delete")

    def test_missing_id_is_an_error(self):
        img = self.write_image()
        self.write_list([self.entry_for(img, source="stash", ident=None)])
        code, stdout, _ = self.run_stash("--apply")
        self.assertEqual(code, 1)
        self.assertTrue(img.exists())
        lines = recorded_paths(stdout)
        self.assertEqual(lines[0]["action"], "error")

    def test_missing_env_is_a_failure(self):
        os.environ.pop("STASH_URL", None)
        img = self.write_image()
        self.write_list([self.entry_for(img, source="stash", ident=77)])
        code, stdout, _ = self.run_stash("--apply")
        self.assertEqual(code, 1)
        self.assertTrue(img.exists())
        lines = recorded_paths(stdout)
        self.assertEqual(lines[0]["action"], "error")


@LO
class TestDeleteInvokeAI(DeleteTestBase):
    def setUp(self):
        super().setUp()
        RecordingInvokeAIDeleteHandler.calls = []
        RecordingInvokeAIDeleteHandler.ok = True
        RecordingInvokeAIDeleteHandler.empty = False
        port = free_port()
        server = serve_in_thread(RecordingInvokeAIDeleteHandler, port)
        wait_for_server(port)
        self.addCleanup(server.shutdown)
        self.set_env("INVOKEAI_URL", f"http://127.0.0.1:{port}")

    def run_invokeai(self, *args, expect_code=0):
        return run_delete_capture(["--list", str(self.list_file), "--root", str(self.tmp), *args])

    def test_apply_deletes_via_invokeai_and_leaves_file(self):
        img = self.write_image()
        self.write_list([self.entry_for(img, source="invokeai", ident="img.png")])
        code, stdout, stderr = self.run_invokeai("--apply")
        self.assertEqual(code, 0)
        self.assertTrue(img.exists())
        self.assertEqual(len(RecordingInvokeAIDeleteHandler.calls), 1)
        method, path, _ = RecordingInvokeAIDeleteHandler.calls[0]
        self.assertEqual(method, "DELETE")
        self.assertEqual(path, "/api/v1/images/i/img.png")

    def test_dry_run_issues_no_api_call(self):
        img = self.write_image()
        self.write_list([self.entry_for(img, source="invokeai", ident="img.png")])
        code, _, _ = self.run_invokeai()
        self.assertEqual(code, 0)
        self.assertEqual(RecordingInvokeAIDeleteHandler.calls, [])
        self.assertTrue(img.exists())

    def test_empty_204_response_counts_as_success(self):
        RecordingInvokeAIDeleteHandler.empty = True
        img = self.write_image()
        self.write_list([self.entry_for(img, source="invokeai", ident="img.png")])
        code, stdout, stderr = self.run_invokeai("--apply")
        self.assertEqual(code, 0)
        lines = recorded_paths(stdout)
        self.assertEqual(lines[0]["action"], "delete")
        self.assertIn("deleted 1", stderr)
        self.assertTrue(img.exists())

    def test_api_failure_leaves_file_and_exits_1(self):
        RecordingInvokeAIDeleteHandler.ok = False
        img = self.write_image()
        self.write_list([self.entry_for(img, source="invokeai", ident="img.png")])
        code, stdout, _ = self.run_invokeai("--apply")
        self.assertEqual(code, 1)
        self.assertTrue(img.exists())

    def test_missing_file_with_id_calls_api(self):
        missing = self.tmp / "nope.png"
        self.write_list([self.entry_for(missing, source="invokeai", ident="nope.png")])
        code, stdout, _ = self.run_invokeai("--apply")
        self.assertEqual(code, 0)
        self.assertEqual(len(RecordingInvokeAIDeleteHandler.calls), 1)


if __name__ == "__main__":
    unittest.main()
