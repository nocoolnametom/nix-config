"""Tests for manga_photo.py: the content gate, LoRA selection, config layering, the model
catalog, reading build-cbz-summary's output, and whole runs against fake ComfyUI and LLM
servers (resume, refusals, fail-fast).

Run from the repo root (offline, in a temporary directory):
  nix shell --impure --expr '(import <nixpkgs> {}).python3.withPackages (p: [ p.pillow ])' \
    -c python3 pkgs/manga-photo/manga_photo.test.py
"""

import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import zipfile
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("mp", os.path.join(HERE, "manga_photo.py"))
mp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mp)

OK = {"minor": False, "no_scene": False}
CATALOG = {
    "zit.base": {"file": "base_zit.safetensors", "paths": ["diffusion_models"]},
    "loras.zit.film": {"file": "film.safetensors", "paths": ["loras"]},
    "loras.zit.ramen": {"file": "ramen.safetensors", "paths": ["loras"]},
}


class Fakes:
    """A fake LLM server and a fake ComfyUI on one port each. `answers` maps a panel
    marker colour (the LLM can't see, so the fake reads the image's centre pixel) to a reply."""

    def __init__(self):
        self.chat_calls, self.prompts, self.uploads = [], [], []
        self.models = ["bill.vision-model", "other-model"]
        self.chat_status = 200
        self.loras = ["film.safetensors", "ramen.safetensors"]
        self.answers = {}
        fakes = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, code, body, ctype="application/json"):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                p = self.path
                if p.endswith("/models"):
                    return self.send(200, {"data": [{"id": m} for m in fakes.models]})
                if p.startswith("/object_info/"):
                    node = p.split("/")[-1]
                    field, values = {
                        "UNETLoader": ("unet_name", ["base_zit.safetensors"]),
                        "CLIPLoaderGGUF": ("clip_name", ["Qwen_3_4b-Q6_K.gguf"]),
                        "VAELoader": ("vae_name", ["z_image_turbo_ae.safetensors"]),
                        "ModelPatchLoader": ("name", ["Z-Image_ControlNet_Union.safetensors"]),
                        "LoraLoaderModelOnly": ("lora_name", fakes.loras),
                    }[node]
                    return self.send(200, {node: {"input": {"required": {field: [values]}}}})
                if p.startswith("/view_metadata/"):
                    return self.send(200, {"modelspec.title": "(filmlook, grain:1.1), more"})
                if p.startswith("/history/"):
                    pid = p.split("/")[-1]
                    return self.send(200, {pid: {"status": {"status_str": "success"},
                                                 "outputs": {"15": {"images": [{"filename": "x.png", "subfolder": "", "type": "output"}]}}}})
                if p.startswith("/view?"):
                    buf = io.BytesIO()
                    Image.new("RGB", (64, 64), (200, 30, 30)).save(buf, "PNG")
                    return self.send(200, buf.getvalue(), "image/png")
                self.send(404, {"error": p})

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(n)
                if self.path.endswith("/chat/completions"):
                    req = json.loads(body)
                    fakes.chat_calls.append(req)
                    if fakes.chat_status != 200:
                        return self.send(fakes.chat_status, {"error": "model not found"})
                    import base64
                    url = req["messages"][0]["content"][0]["image_url"]["url"]
                    im = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))).convert("RGB")
                    marker = im.getpixel((im.width // 2, im.height // 2))
                    key = min(fakes.answers, key=lambda c: sum(abs(a - b) for a, b in zip(c, marker)))
                    return self.send(200, {"choices": [{"message": {"content": "Sure:\n" + json.dumps(fakes.answers[key])}}]})
                if self.path == "/upload/image":
                    name = re.search(rb'filename="([^"]+)"', body).group(1).decode()
                    fakes.uploads.append(name)
                    return self.send(200, {"name": name})
                if self.path == "/prompt":
                    fakes.prompts.append(json.loads(body)["prompt"])
                    return self.send(200, {"prompt_id": f"p{len(fakes.prompts)}"})
                self.send(404, {})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()


# Panel marker colours: the fake LLM answers by the colour at the panel's centre.
GREEN, BLUE, YELLOW = (0, 160, 0), (0, 0, 200), (220, 200, 0)


def make_book(folder):
    """A two-page CBZ: page 001 has two panels (green, blue) and a balloon in the green one;
    page 002 has one panel (yellow). Plus the matching Magi file."""
    def page(panels):
        im = Image.new("RGB", (400, 600), "white")
        d = ImageDraw.Draw(im)
        for box, colour in panels:
            d.rectangle(box, fill=colour, outline="black", width=3)
        return im
    p1 = page([((20, 20, 380, 280), GREEN), ((20, 300, 380, 580), BLUE)])
    ImageDraw.Draw(p1).ellipse((40, 40, 140, 120), fill="white", outline="black", width=3)  # balloon
    p2 = page([((20, 20, 380, 580), YELLOW)])
    cbz = os.path.join(folder, "book.cbz")
    with zipfile.ZipFile(cbz, "w") as z:
        for name, im in [("001.png", p1), ("002.png", p2)]:
            buf = io.BytesIO()
            im.save(buf, "PNG")
            z.writestr(name, buf.getvalue())
    magi = os.path.join(folder, "magi.json")
    with open(magi, "w") as f:
        json.dump([{"page": "001", "detections": {"panels": [[20, 20, 380, 280], [20, 300, 380, 580]], "texts": [[60, 60, 120, 100]]}},
                   {"page": "002", "detections": {"panels": [[20, 20, 380, 580]], "texts": []}}], f)
    return cbz, magi


def answer(prompt="A man at a counter.", features=None, **checks):
    a = {"checks": {**OK, **checks}, "reason": "", "people": 1, "prompt": prompt}
    if features is not None:
        a["features"] = features
    return a


class GuardTest(unittest.TestCase):
    def test_gate(self):
        cases = [
            ({"checks": OK, "prompt": "a man"}, None),
            ({"checks": {**OK, "no_scene": True}, "prompt": "x"}, "refuse"),
            ({"checks": {**OK, "minor": True}, "prompt": "a boy"}, None),
            ({"checks": {"minor": False}, "prompt": "x"}, "refuse"),  # missing no_scene
            ({"checks": {**OK, "no_scene": "no"}, "prompt": "x"}, "refuse"),
            ({"prompt": "x"}, "refuse"),
            ({"skip": False, "prompt": "x"}, "refuse"),
            ({"checks": OK, "prompt": "  "}, "refuse"),
            ("not a dict", "refuse"),
        ]
        for pr, want in cases:
            with self.subTest(pr=pr):
                self.assertEqual(mp.content_gate(pr) is None, want is None, mp.content_gate(pr))

    def test_prompt_leave_empty_names_only_blocking_checks(self):
        # A non-blocking check must still get a photo prompt (the "minor" regression).
        text = mp.build_prompt("- X: y")
        rule = text[text.index("Leave empty"):]
        for k in mp.GUARD_BLOCKING:
            self.assertIn(f'"{k}"', rule)
        self.assertNotIn('"minor"', rule)

    def test_features_asked_separately(self):
        text = mp.build_prompt("-", {"ramen": "ramen visible"})
        self.assertIn('"features": {"ramen": <true|false>}', text)
        self.assertIn("- ramen: ramen visible", text)


class LoraTest(unittest.TestCase):
    def test_selection(self):
        cfg = [{"model": "loras.zit.ramen", "weight": 0.8, "when": {"ramen": "ramen visible"}, "trigger": "ramen"},
               {"model": "street.safetensors", "weight": 0.6, "when": {"street": "street", "crowd": "crowd"}}]
        loras, feats = mp.load_loras(cfg, ["loras.zit.film:0.35"], CATALOG)
        self.assertEqual(feats, {"ramen": "ramen visible", "street": "street", "crowd": "crowd"})
        self.assertEqual([lo["file"] for lo in loras], ["ramen.safetensors", "street.safetensors", "film.safetensors"])

        def pick(f):
            return [lo["file"] for lo, _ in mp.choose_loras({"features": f} if f is not None else {}, loras)]
        self.assertEqual(pick({"ramen": True, "street": True, "crowd": False}), ["ramen.safetensors", "film.safetensors"])
        self.assertEqual(pick({"ramen": False, "street": True, "crowd": True}), ["street.safetensors", "film.safetensors"])
        self.assertEqual(pick({"ramen": "yes"}), ["film.safetensors"])  # not literally true: off
        self.assertEqual(pick(None), ["film.safetensors"])

    def test_rejections(self):
        bad = [
            ([{"model": "x.safetensors", "when": {"no_scene": "q"}}], [], "clashes"),
            ([{"model": "a.safetensors", "when": {"k": "q1"}}, {"model": "b.safetensors", "when": {"k": "q2"}}], [], "two different"),
            ([], ["nocolon"], "NAME:WEIGHT"),
            ([{"model": "zit.bse"}], [], "did you mean zit.base"),
            ([{"model": "x.safetensors", "wieght": 1}], [], "unknown keys"),
        ]
        for cfg, cli, msg in bad:
            with self.subTest(msg=msg), self.assertRaises(SystemExit) as cm:
                mp.load_loras(cfg, cli, CATALOG)
            self.assertIn(msg, str(cm.exception))

    def test_workflow_chain(self):
        files = {"unet": "u.gguf", "text_encoder": "t.safetensors", "vae": "v", "controlnet": "c"}
        g = mp.workflow("p", "c.png", 512, 512, 0.5, "canny", files, mp.DEFAULTS["render"], 1.0, [("a", 0.8), ("b", 0.3)])
        self.assertEqual(g["1"]["class_type"], "UnetLoaderGGUF")
        self.assertEqual(g["2"]["class_type"], "CLIPLoader")
        self.assertEqual(g["4"]["inputs"]["model"], ["L1", 0])
        self.assertEqual(g["L1"]["inputs"]["model"], ["L0", 0])
        self.assertEqual(g["L0"]["inputs"]["model"], ["1", 0])
        g0 = mp.workflow("p", "c.png", 512, 512, 0.5, "lines", files, mp.DEFAULTS["render"])
        self.assertEqual(g0["4"]["inputs"]["model"], ["1", 0])
        self.assertFalse(any(k.startswith("L") for k in g0))


class ConfigTest(unittest.TestCase):
    def test_layering(self):
        with tempfile.TemporaryDirectory() as d:
            system, user, run = Path(d, "system.toml"), Path(d, "user.toml"), Path(d, "run.toml")
            system.write_text('[servers]\nllm_model = "sys"\ncomfyui = "http://sys"\n[[loras]]\nmodel = "a.safetensors"\n')
            user.write_text('[servers]\nllm_model = "user"\n[render]\nstrengths = [0.4, 0.6]\n')
            run.write_text('[[loras]]\nmodel = "b.safetensors"\nweight = 0.5\n[loras.when]\nramen = "ramen"\n')
            cfg = mp.load_config([run], system=system, user=user)
            self.assertEqual(cfg["servers"]["llm_model"], "user")
            self.assertEqual(cfg["servers"]["comfyui"], "http://sys")
            self.assertEqual(cfg["render"]["strengths"], [0.4, 0.6])
            self.assertEqual(cfg["render"]["seed"], 1)  # default kept
            self.assertEqual([lo["model"] for lo in cfg["loras"]], ["b.safetensors"])  # replaced, not appended
            self.assertEqual(cfg["loras"][0]["when"], {"ramen": "ramen"})
            run.write_text('[render]\nstrenghts = [0.5]\n')
            with self.assertRaises(SystemExit) as cm:
                mp.load_config([run], system=system, user=user)
            self.assertIn("unknown key render.strenghts", str(cm.exception))
            with self.assertRaises(SystemExit):
                mp.load_config([Path(d, "missing.toml")], system=system, user=user)

    def test_resolve(self):
        self.assertEqual(mp.resolve_model("zit.base", CATALOG), "base_zit.safetensors")
        self.assertEqual(mp.resolve_model("raw_file.gguf", CATALOG), "raw_file.gguf")
        with self.assertRaises(SystemExit):
            mp.resolve_model("not.a.model", CATALOG)


# What build-cbz-summary writes: C1 named (once unsure, "Ed?"), C2 never named, so its
# panels carry "C2 (look...)" labels.
SUMMARY = {"source": "book.cbz", "cast": {"C1": {"name": "Ed", "look": "short, blond braid"},
                                          "C2": {"name": None, "look": "very tall, full plate armour"}}}
PAGES = [{"page": "001", "panels": [{"characters": ["Ed?", "C2 (very tall, full plate armour)"]}, {"characters": []}]},
         {"page": "002", "panels": [{"characters": ["Ed"]}]}]


def write_screenplay(folder):
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "summary.json"), "w") as f:
        json.dump(SUMMARY, f)
    with open(os.path.join(folder, "pages.jsonl"), "w") as f:
        f.writelines(json.dumps(p) + "\n" for p in PAGES)


class ScreenplayTest(unittest.TestCase):
    def test_unsure_and_unnamed_characters_keep_their_look(self):
        with tempfile.TemporaryDirectory() as d:
            write_screenplay(d)
            looks, on_page = mp.load_screenplay(d)
            self.assertEqual(looks, {"Ed": "short, blond braid", "C2": "very tall, full plate armour"})
            self.assertEqual(on_page, {"001": {"Ed", "C2"}, "002": {"Ed"}})
            # build-cbz-summary --json: one document, the same answer.
            doc = os.path.join(d, "book.json")
            with open(doc, "w") as f:
                json.dump(dict(SUMMARY, pages=PAGES), f)
            self.assertEqual(mp.load_screenplay(doc), (looks, on_page))


class BuildCbzSummaryTest(unittest.TestCase):
    """manga-photo reads build-cbz-summary's work folder and its Magi page labels, so both
    tools must name them the same way (pkgs/build-cbz-summary)."""

    def test_same_work_folder_and_page_labels(self):
        path = os.path.join(HERE, "..", "build-cbz-summary", "build_cbz_summary.py")
        spec = importlib.util.spec_from_file_location("bcs", path)
        bcs = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bcs)
        with tempfile.TemporaryDirectory() as d:
            os.environ["XDG_CACHE_HOME"] = os.path.join(d, "cache")
            cbz, _ = make_book(d)
            self.assertEqual(mp.summary_work_folder(cbz), bcs.default_work(cbz))
            names = ["ch1/010.png", "ch1/2.jpg", "ch1/1.png", ".hidden.png", "OEBPS/p1.xhtml", "x/a.b.webp"]
            with zipfile.ZipFile(os.path.join(d, "many.cbz"), "w") as z:
                for n in names:
                    z.writestr(n, b"")
            with zipfile.ZipFile(os.path.join(d, "many.cbz")) as z:
                self.assertEqual(mp.list_pages(z), bcs.screenplay.list_pages(z))
            for n in names:
                self.assertEqual(mp.page_label(n), bcs.screenplay.page_label(n))

    def test_same_sidecars(self):
        path = os.path.join(HERE, "..", "build-cbz-summary", "build_cbz_summary.py")
        spec = importlib.util.spec_from_file_location("bcs", path)
        bcs = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bcs)
        with tempfile.TemporaryDirectory() as d:
            cbz, _ = make_book(d)
            self.assertEqual(mp.book_key(cbz), bcs.book_key(cbz))
            theirs = bcs.sidecar.paths(cbz)
            self.assertEqual(mp.sidecar_paths(cbz), {k: theirs[k] for k in ("magiv", "screenplay")})
            self.assertEqual((mp.MAGIV_FORMAT, mp.SCREENPLAY_FORMAT), (bcs.sidecar.MAGIV_FORMAT, bcs.sidecar.SCREENPLAY_FORMAT))


class RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.fakes = Fakes()
        self.cbz, self.magi = make_book(self.d)
        self.catalog = os.path.join(self.d, "catalog.json")
        with open(self.catalog, "w") as f:
            json.dump(CATALOG, f)
        self.cfgfile = os.path.join(self.d, "run.toml")
        with open(self.cfgfile, "w") as f:
            f.write(f'[servers]\ncomfyui = "{self.fakes.url}"\nllm = "{self.fakes.url}/api/v1"\nllm_model = "bill.vision-model"\n'
                    f'[models]\ncatalog = "{self.catalog}"\n[render]\nmodel = "zit.base"\n'
                    '[[loras]]\nmodel = "loras.zit.film"\nweight = 0.3\n'
                    '[[loras]]\nmodel = "loras.zit.ramen"\nweight = 0.8\ntrigger = "ramen"\n[loras.when]\nramen = "ramen visible"\n')
        self.out = os.path.join(self.d, "out")
        # green: renders with the ramen LoRA; blue: refused (no_scene); yellow: renders, a minor in it.
        self.fakes.answers = {GREEN: answer("A bowl of ramen.", {"ramen": True}),
                              BLUE: answer("", {"ramen": False}, no_scene=True),
                              YELLOW: answer("A boy in a street.", {"ramen": False}, minor=True)}

    def tearDown(self):
        self.fakes.close()
        self.tmp.cleanup()

    def run_tool(self, *extra, magi=True):
        # No system or user config, no real cache: only the test's own files.
        mp.SYSTEM_CONFIG = Path(self.d, "none.toml")
        os.environ["XDG_CONFIG_HOME"] = os.path.join(self.d, "xdg")
        os.environ["XDG_CACHE_HOME"] = os.path.join(self.d, "cache")
        err = io.StringIO()
        with redirect_stderr(err):
            mp.main([self.cbz, "-o", self.out, *(["--magi", self.magi] if magi else []), "--config", self.cfgfile, *extra])
        return err.getvalue()

    def test_inputs_found_in_build_cbz_summary_work_folder(self):
        os.environ["XDG_CACHE_HOME"] = os.path.join(self.d, "cache")
        work = mp.summary_work_folder(self.cbz)
        self.assertTrue(work.startswith(os.path.join(self.d, "cache", "build-cbz-summary", "book-")))
        write_screenplay(work)
        os.replace(self.magi, os.path.join(work, "magi.json"))
        self.run_tool("--pages", "001", "--panels", "1", magi=False)
        text = self.fakes.chat_calls[0]["messages"][0]["content"][-1]["text"]
        self.assertIn("- C2: very tall, full plate armour", text)
        self.assertIn("- Ed: short, blond braid", text)

    def write_sidecars(self, key):
        side = mp.sidecar_paths(self.cbz)
        os.makedirs(os.path.dirname(side["magiv"]))
        os.makedirs(os.path.dirname(side["screenplay"]))
        with open(self.magi) as f:
            pages = json.load(f)
        with open(side["magiv"], "w") as f:
            json.dump({"format": mp.MAGIV_FORMAT, "book_key": key, "pages": pages}, f)
        with open(side["screenplay"], "w") as f:
            json.dump(dict(SUMMARY, pages=PAGES, format=mp.SCREENPLAY_FORMAT, book_key=key), f)
        os.remove(self.magi)

    def test_inputs_found_in_sidecars_beside_the_book(self):
        self.write_sidecars(mp.book_key(self.cbz))
        err = self.run_tool("--pages", "001", "--panels", "1", magi=False)
        self.assertIn(".magiv", err)
        text = self.fakes.chat_calls[0]["messages"][0]["content"][-1]["text"]
        self.assertIn("- C2: very tall, full plate armour", text)
        self.assertIn("- Ed: short, blond braid", text)

    def test_sidecars_for_other_pages_are_ignored(self):
        self.write_sidecars("0000000000")
        with self.assertRaises(SystemExit) as cm:
            self.run_tool(magi=False)
        self.assertIn("Run build-cbz-summary -i", str(cm.exception))

    def test_no_magi_output_says_how_to_make_it(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_tool(magi=False)
        self.assertIn("Run build-cbz-summary -i", str(cm.exception))
        self.assertEqual(self.fakes.chat_calls, [])

    def test_full_run_then_resume(self):
        log = self.run_tool()
        self.assertIn("refused by content gate (no_scene", log)
        self.assertEqual(len(self.fakes.chat_calls), 3)
        self.assertEqual(len(self.fakes.prompts), 2)  # the refused panel is never sent to ComfyUI
        green, yellow = self.fakes.prompts
        green_loras = sorted(n["inputs"]["lora_name"] for n in green.values() if n["class_type"] == "LoraLoaderModelOnly")
        yellow_loras = [n["inputs"]["lora_name"] for n in yellow.values() if n["class_type"] == "LoraLoaderModelOnly"]
        self.assertEqual(green_loras, ["film.safetensors", "ramen.safetensors"])
        self.assertEqual(yellow_loras, ["film.safetensors"])
        self.assertEqual(green["10"]["inputs"]["text"], "A bowl of ramen, filmlook, grain, ramen")  # triggers in config order
        self.assertEqual(green["1"]["inputs"]["unet_name"], "base_zit.safetensors")
        self.assertEqual(sorted(os.listdir(os.path.join(self.out, "panels"))), ["001-p1.png", "002-p1.png"])
        with zipfile.ZipFile(os.path.join(self.out, "book-photo.cbz")) as z:
            self.assertEqual(z.namelist(), ["001.jpg", "002.jpg"])
        rebuilt = Image.open(os.path.join(self.out, "pages", "001.jpg"))
        self.assertEqual(rebuilt.size, (800, 1200))  # page_scale 2
        self.assertGreater(rebuilt.getpixel((400, 300))[0], 150)  # green panel now the (red) render
        self.assertLess(rebuilt.getpixel((400, 900))[0], 60)  # refused blue panel left as drawn
        self.assertEqual(rebuilt.getpixel((180, 160)), (255, 255, 255))  # balloon laid back on
        # Resume: nothing asked or rendered again.
        self.run_tool()
        self.assertEqual(len(self.fakes.chat_calls), 3)
        self.assertEqual(len(self.fakes.prompts), 2)

    def test_wrong_llm_model_suggests_the_right_one(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_tool("--llm-model", "user.vision-model")
        self.assertIn("did you mean bill.vision-model", str(cm.exception))
        self.assertEqual(self.fakes.chat_calls, [])

    def test_llm_refusal_stops_the_run_at_once(self):
        self.fakes.chat_status = 404
        with self.assertRaises(SystemExit) as cm:
            self.run_tool()
        self.assertIn("HTTP 404", str(cm.exception))
        self.assertEqual(len(self.fakes.chat_calls), 1)

    def test_missing_lora_found_before_any_work(self):
        self.fakes.loras = ["film.safetensors"]
        with self.assertRaises(SystemExit) as cm:
            self.run_tool()
        self.assertIn("no LoRA 'ramen.safetensors'", str(cm.exception))
        self.assertEqual(self.fakes.chat_calls, [])

    def test_list_models(self):
        mp.SYSTEM_CONFIG = Path(self.d, "none.toml")
        out = io.StringIO()
        sys_stdout, sys.stdout = sys.stdout, out
        try:
            mp.main(["--config", self.cfgfile, "--list-models", "lora"])
        finally:
            sys.stdout = sys_stdout
        self.assertEqual([line.split("\t")[0] for line in out.getvalue().splitlines()], ["loras.zit.film", "loras.zit.ramen"])


if __name__ == "__main__":
    unittest.main()
