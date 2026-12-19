"""manga-photo: rebuild manga pages as photorealistic comics with Z-Image Turbo on ComfyUI.

  manga-photo BOOK.cbz -o OUT [--pages all]      # after build-cbz-summary -i BOOK.cbz
  manga-photo BOOK.cbz -o OUT --magi BOOK-magi.json [--screenplay DIR] [--pages all]
  manga-photo --list-models [TEXT]
  manga-photo --show-config

For each panel Magiv3 found: blank the speech balloons, ask a vision LLM (OpenAI-style
chat API) for a live-action photo prompt, render it on ComfyUI with Z-Image Turbo guided
by the panel's edges (ControlNet Union), then put the rendered panels back into their
frames with the original balloons on top. Output in OUT:
  panels/<page>-p<n>.png   each panel's render at full resolution (the first
                           control x strength x end given)
  pages/<page>.jpg         the page rebuilt; panels not rendered (too small, refused,
                           failed) stay as drawn
  <book>-photo.cbz         every rebuilt page in the folder, in reading order
  <page>-p<n>/             workings: original and clean crops, prompt.json, renders
  sheet-*.jpg              side-by-side comparisons, when several settings are rendered
  run-config.json          the settings the run used
  renders.jsonl            one line per render: settings, LoRAs, seconds
Reruns resume: a panel with prompt.json and its renders on disk is not asked or rendered
again (delete its folder to redo it).

Inputs: the files build-cbz-summary --sidecars keeps beside the book (.magiv/BOOK.json and
.screenplay/BOOK.json, used when they are for this book's pages), else its work folder for the
book, which holds both (found the way build-cbz-summary names it:
~/.cache/build-cbz-summary/<book>-<hash of its pages>, so the same book is found wherever it
lives; --work names another, and skips the sidecars). --magi and --screenplay override both:
--magi is Magiv3's output for the book (a .magiv file, or a JSON list with, per page, "page" and
"detections" {"panels", "texts"} boxes and optional "ocr" {"bboxes"}). --screenplay is a
screenplay folder (summary.json with "cast" {id: {"name", "look"}}, and pages.jsonl with
per-page "panels"[]."characters"), or the single file build-cbz-summary --json writes; it
lets the prompts keep each character's look. Without one the panels are still rendered.

Configuration: TOML, read in order, each overriding the one before key by key:
/etc/manga-photo/config.toml, then $XDG_CONFIG_HOME/manga-photo/config.toml (or
~/.config/...), then each --config FILE; command-line options override them all.
A file that sets loras replaces the loras before it; --lora adds to them.

  [servers]
  comfyui = "http://comfy.example:8188"
  llm = "http://127.0.0.1:13305/api/v1"      # OpenAI-style base URL
  llm_model = "some-vision-model"
  api_key_file = "/run/secrets/llm-key"       # optional

  [models]                                    # the fixed parts of the graph
  catalog = "/path/models.json"               # optional: {name: {"file": ...}}
  text_encoder = "Qwen_3_4b-Q6_K.gguf"
  vae = "z_image_turbo_ae.safetensors"
  controlnet = "Z-Image_ControlNet_Union.safetensors"

  [render]
  model = "z_image_turbo.safetensors"         # diffusion model
  controls = ["canny"]                        # canny, lines, canny-smooth, lines-smooth
  strengths = [0.5]
  ends = [1.0]
  seed = 1
  steps = 8
  shift = 3.0
  min_panel_frac = 0.06                       # skip panels smaller than this share of the page
  page_scale = 2.0                            # rebuilt pages: original size times this
  balloons = true                             # lay the original balloons back on

  [[loras]]
  model = "film-look.safetensors"
  weight = 0.35                               # no "when": every panel

  [[loras]]
  model = "ramen.safetensors"
  weight = 0.8
  trigger = "ramen"                           # added to the prompt; omitted: read from the
  [loras.when]                                # LoRA's metadata if it has one ("" for none)
  ramen = "a bowl of ramen or noodle soup is clearly visible"

Every model setting (render.model, loras' model, the [models] files) takes either a
ComfyUI file name or a name from the catalog; --list-models shows the catalog.

A conditional LoRA is used only when the LLM answers every one of its "when" questions
true (asked in the same call that writes the photo prompt); a missing or unclear answer
leaves it off. A refused panel (blank or no scene) is not rendered at all.

CONTENT GATE: every panel passes content_gate() first; see GUARD_FIELDS. It fails closed.
It lives in this file, not in the configuration, so no config can turn it off.
"""

import argparse
import base64
import copy
import difflib
import hashlib
import io
import json
import os
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

# ======================================================================================
# CONTENT GATE (1 of 2): the questions the vision LLM must answer for every panel.
# Each GUARD_FIELDS entry is a yes/no question; content_gate() below refuses the panel if
# any blocking answer is true, missing or not a boolean. To add a rule, add one entry here
# (and to GUARD_BLOCKING if it should stop the render): the prompt and the gate both read
# these, so nothing else needs changing.
# ======================================================================================
GUARD_FIELDS = {
    "minor": "anyone who appears to be under 18",
    "no_scene": "nothing to photograph: pure text, a sound effect, a black or blank panel",
}
# Refuse the panel when one of these is true. "minor" is recorded but not blocking on its
# own, so panels with children still render; blank/text-only panels are skipped.
GUARD_BLOCKING = ("no_scene",)

PROMPT = """This is one panel from a manga (text balloons have been blanked out). Write a prompt
for a photorealistic image generator that recreates this exact panel as a live-action film still.

Known characters and their lasting looks (use them for anyone you recognise; real-world adults):
{cast}

First answer each check about the panel with true or false:
{checks}
{features}
Reply with JSON only:
{{"checks": {{{check_keys}}}, "reason": "<if any check is true, which and why>",{feature_keys}
  "people": <number of people visible>,
  "prompt": "<one paragraph, 60-120 words: shot type and camera angle; each person's position in
  the frame, pose, gesture and facial expression; their hair, clothing and build; the setting,
  props and lighting. Describe only what the panel shows, framed the same way. Natural human
  proportions. Photorealistic, cinematic film still, 35mm photo, natural light. No text, no
  speech balloons, no manga effects. Leave empty only if {blocking} is true.>"}}"""


def build_prompt(cast, features=None):
    """features: {name: question} for LoRA conditions; asked separately from the guard checks."""
    feat = feat_keys = ""
    if features:
        questions = "\n".join(f"- {k}: {v}" for k, v in features.items())
        feat = f"\nThen answer each of these about the panel with true or false:\n{questions}\n"
        feat_keys = '\n  "features": {' + ", ".join(f'"{k}": <true|false>' for k in features) + "},"
    # The "leave empty" rule names only the blocking checks; a non-blocking check (minor)
    # must still get a prompt, or the empty-prompt rule in content_gate() would refuse it.
    return PROMPT.format(cast=cast, features=feat, feature_keys=feat_keys,
                         blocking=" or ".join(f'"{k}"' for k in GUARD_BLOCKING),
                         checks="\n".join(f"- {k}: {v}" for k, v in GUARD_FIELDS.items()),
                         check_keys=", ".join(f'"{k}": <true|false>' for k in GUARD_FIELDS))


# ======================================================================================
# CONTENT GATE (2 of 2): the gate. A panel is rendered only if this returns None.
# Fails closed: an unparsed reply, a missing check or a non-boolean answer all refuse.
# ======================================================================================
def content_gate(pr):
    """Return a refusal reason for this panel, or None if it may be rendered."""
    if not isinstance(pr, dict) or not isinstance(pr.get("checks"), dict):
        return "no guard answers in the LLM reply"
    checks = pr["checks"]
    for k in GUARD_FIELDS:
        if not isinstance(checks.get(k), bool):
            return f"guard check '{k}' missing or not true/false"
    hits = [k for k in GUARD_BLOCKING if checks[k]]
    if hits:
        return f"{', '.join(hits)}: {pr.get('reason', '')}"
    if not (pr.get("prompt") or "").strip():
        return "empty prompt"
    return None


# ======================================================================================
# Configuration
# ======================================================================================
DEFAULTS = {
    "servers": {"comfyui": "http://127.0.0.1:8188", "llm": "http://127.0.0.1:13305/api/v1",
                "llm_model": "", "api_key_file": ""},
    "models": {"catalog": "", "text_encoder": "Qwen_3_4b-Q6_K.gguf", "vae": "z_image_turbo_ae.safetensors",
               "controlnet": "Z-Image_ControlNet_Union.safetensors"},
    "render": {"model": "z_image_turbo_bf16.safetensors", "controls": ["canny"], "strengths": [0.5],
               "ends": [1.0], "seed": 1, "steps": 8, "shift": 3.0, "min_panel_frac": 0.06,
               "page_scale": 2.0, "balloons": True},
    "loras": [],
}
SYSTEM_CONFIG = Path("/etc/manga-photo/config.toml")


def user_config_path():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(base) / "manga-photo" / "config.toml"


def merge_config(cfg, over, source):
    """Lay `over` (one parsed file) onto `cfg`. Unknown sections or keys are errors, so a
    typo doesn't silently do nothing."""
    for section, value in over.items():
        if section not in DEFAULTS:
            raise SystemExit(f"{source}: unknown section [{section}] (known: {', '.join(DEFAULTS)})")
        if section == "loras":
            if not isinstance(value, list):
                raise SystemExit(f"{source}: loras must be a list of [[loras]] tables")
            cfg["loras"] = copy.deepcopy(value)
            continue
        if not isinstance(value, dict):
            raise SystemExit(f"{source}: [{section}] must be a table")
        for k, v in value.items():
            if k not in DEFAULTS[section]:
                raise SystemExit(f"{source}: unknown key {section}.{k} (known: {', '.join(DEFAULTS[section])})")
            cfg[section][k] = v
    return cfg


def load_config(extra_files=(), system=SYSTEM_CONFIG, user=None):
    cfg = copy.deepcopy(DEFAULTS)
    user = user_config_path() if user is None else user
    for path, required in [(system, False), (user, False)] + [(Path(f), True) for f in extra_files]:
        if not path.exists():
            if required:
                raise SystemExit(f"config file not found: {path}")
            continue
        try:
            with open(path, "rb") as f:
                merge_config(cfg, tomllib.load(f), path)
        except tomllib.TOMLDecodeError as e:
            raise SystemExit(f"{path}: {e}")
    return cfg


def load_catalog(path):
    if not path:
        return {}
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        raise SystemExit(f"model catalog {path}: {e}")


def resolve_model(name, catalog):
    """A catalog name becomes its file; anything else is taken as a ComfyUI file name."""
    entry = catalog.get(name)
    if entry:
        return entry["file"]
    if "." in os.path.basename(name) and re.search(r"\.(safetensors|gguf|ckpt|pt|pth|bin)$", name):
        return name
    near = difflib.get_close_matches(name, list(catalog), n=3)
    hint = f" (did you mean {', '.join(near)}?)" if near else ""
    raise SystemExit(f"unknown model {name!r}: not in the catalog and not a model file name{hint}")


# ======================================================================================
# LoRA selection. Runs only for panels content_gate() let through. A conditional LoRA is
# used only when every one of its "when" answers is literally true.
# ======================================================================================
def load_loras(cfg_loras, cli_loras, catalog):
    """Normalise the config's loras plus --lora NAME:WEIGHT into a list of dicts and the
    {name: question} features the LLM must answer."""
    loras = []
    for entry in cfg_loras or []:
        if not isinstance(entry, dict) or not entry.get("model"):
            raise SystemExit(f"LoRA without a model: {entry!r}")
        unknown = set(entry) - {"model", "weight", "trigger", "when"}
        if unknown:
            raise SystemExit(f"LoRA {entry['model']!r}: unknown keys {sorted(unknown)}")
        loras.append(dict(entry))
    for spec in cli_loras or []:
        name, _, weight = spec.rpartition(":")
        if not name:
            raise SystemExit(f"--lora wants NAME:WEIGHT, got {spec!r}")
        loras.append({"model": name, "weight": float(weight)})
    features = {}
    for lora in loras:
        lora["file"] = resolve_model(lora["model"], catalog)
        lora["weight"] = float(lora.get("weight", 1.0))
        for name, question in (lora.get("when") or {}).items():
            if name in GUARD_FIELDS:
                raise SystemExit(f"LoRA condition {name!r} clashes with a content-guard check; rename it")
            if features.get(name, question) != question:
                raise SystemExit(f"LoRA condition {name!r} has two different questions")
            features[name] = question
    return loras, features


def choose_loras(pr, loras):
    """Return [(lora, reason)] for this panel."""
    feats = pr.get("features") if isinstance(pr.get("features"), dict) else {}
    chosen = []
    for lora in loras:
        when = lora.get("when") or {}
        if all(feats.get(k) is True for k in when):
            chosen.append((lora, "always" if not when else " & ".join(when)))
    return chosen


# ======================================================================================
# Pages
# ======================================================================================
IMG_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif"}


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
    """Page images in reading order. EPUB-converted CBZs keep their order in HTML files."""
    names = [n for n in zf.namelist() if not n.endswith("/")]
    images = [n for n in names if PurePosixPath(n).suffix.lower() in IMG_EXT and not PurePosixPath(n).name.startswith(".")]
    htmls = sorted((n for n in names if n.lower().endswith((".html", ".xhtml", ".htm"))), key=natural_key)
    if htmls and images:
        order, seen, imgset = [], set(), set(images)
        for h in htmls:
            p = _ImgSrc()
            p.feed(zf.read(h).decode("utf-8", "replace"))
            for src in p.srcs:
                parts = []
                for seg in str(PurePosixPath(h).parent / src).split("/"):
                    if seg == "..":
                        if parts:
                            parts.pop()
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
    """As build-cbz-summary's screenplay.page_label (a test checks)."""
    return PurePosixPath(name).stem


def book_key(cbz):
    """build-cbz-summary's key for the book's pages (same rule as its book_key): their names,
    sizes and CRCs, so a rewritten ComicInfo.xml or a moved file keeps it."""
    with zipfile.ZipFile(cbz) as zf:
        parts = [f"{n}|{zf.getinfo(n).file_size}|{zf.getinfo(n).CRC}" for n in list_pages(zf)]
    return hashlib.sha1("\n".join(parts).encode()).hexdigest()[:10]


def summary_work_folder(cbz):
    """build-cbz-summary's default work folder for this book (same rule as its default_work)."""
    stem = os.path.splitext(os.path.basename(cbz))[0]
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "build-cbz-summary", f"{stem}-{book_key(cbz)}")


# build-cbz-summary --sidecars keeps its output beside the book (pkgs/build-cbz-summary/sidecar.py;
# keep these in step, a test checks): .magiv/BOOK.json and .screenplay/BOOK.json.
MAGIV_FORMAT = "build-cbz-summary/magiv 1"
SCREENPLAY_FORMAT = "build-cbz-summary/screenplay 1"


def sidecar_paths(cbz):
    folder = os.path.dirname(os.path.abspath(cbz))
    stem = os.path.splitext(os.path.basename(cbz))[0]
    return {"magiv": os.path.join(folder, ".magiv", stem + ".json"),
            "screenplay": os.path.join(folder, ".screenplay", stem + ".json")}


def sidecar_for(path, fmt, key):
    """path if it is a build-cbz-summary sidecar in this format for these pages, else None."""
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    return path if isinstance(doc, dict) and doc.get("format") == fmt and doc.get("book_key") == key else None


def find_inputs(a):
    """Fill a.magi and a.screenplay where not given: from the sidecar files beside the book
    (build-cbz-summary --sidecars), else from build-cbz-summary's work folder."""
    if not (a.magi and a.screenplay) and not a.work:
        key, side = book_key(a.cbz), sidecar_paths(a.cbz)
        a.magi = a.magi or sidecar_for(side["magiv"], MAGIV_FORMAT, key)
        a.screenplay = a.screenplay or sidecar_for(side["screenplay"], SCREENPLAY_FORMAT, key)
    work = a.work or summary_work_folder(a.cbz)
    if not a.magi:
        if not os.path.exists(os.path.join(work, "magi.json")):
            raise SystemExit(f"no Magiv3 output for this book: {work}/magi.json is missing.\n"
                             f"Run build-cbz-summary -i {a.cbz} first, or pass --magi FILE.")
        a.magi = os.path.join(work, "magi.json")
    if not a.screenplay and os.path.exists(os.path.join(work, "summary.json")):
        a.screenplay = work
    print(f"magi: {a.magi}\nscreenplay: {a.screenplay or '(none: characters keep no look)'}", file=sys.stderr)


def character_key(label):
    """A screenplay character label to its cast key: "Ed?" -> "Ed", "C3? (tall man...)" -> "C3"."""
    return re.sub(r"\s*\(.*$", "", str(label)).strip().rstrip("?").strip()


def load_screenplay(path):
    """(looks {name or id: look}, on_page {page: {names or ids}}) from a screenplay folder,
    its summary.json, or build-cbz-summary's --json document."""
    if not path:
        return {}, {}
    summary = os.path.join(path, "summary.json") if os.path.isdir(path) else path
    with open(summary) as f:
        summ = json.load(f)
    looks = {}
    for cid, c in (summ.get("cast") or {}).items():
        if c.get("look"):
            looks[c.get("name") or cid] = c["look"]
    pages = summ.get("pages")
    if pages is None:
        pages_file = os.path.join(os.path.dirname(summary), "pages.jsonl")
        pages = []
        if os.path.exists(pages_file):
            with open(pages_file) as f:
                pages = [json.loads(line) for line in f if line.strip()]
    on_page = {str(p.get("page")): {character_key(c) for pan in p.get("panels") or [] for c in pan.get("characters") or []}
               for p in pages}
    return looks, on_page


# ======================================================================================
# Servers
# ======================================================================================
class FatalError(Exception):
    """Stops the run: every later panel would fail the same way."""


def http_json(url, body=None, key=None, timeout=600):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = json.dumps(body).encode() if body is not None else None
    with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=timeout) as r:
        return json.load(r)


def check_llm(servers, key):
    """Fail before any work if the LLM server is unreachable or lacks the model."""
    if not servers["llm_model"]:
        raise SystemExit("no LLM model set: servers.llm_model in a config file, or --llm-model")
    url = servers["llm"].rstrip("/") + "/models"
    try:
        ids = [m["id"] for m in http_json(url, key=key, timeout=60).get("data", [])]
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise SystemExit(f"LLM server {servers['llm']}: {e}")
    want = servers["llm_model"]
    # Lemonade lists custom models without their "user." prefix but accepts either.
    if want not in ids and want.removeprefix("user.") not in ids:
        near = difflib.get_close_matches(want, ids, n=3, cutoff=0.5)
        hint = f"did you mean {', '.join(near)}?" if near else f"it has: {', '.join(ids)}"
        raise SystemExit(f"LLM server {servers['llm']} has no model {want!r}; {hint}")


def llm_prompt(servers, key, img, cast, features=None):
    buf = io.BytesIO()
    im = img.copy()
    im.thumbnail((1024, 1024))
    im.save(buf, "JPEG", quality=90)
    body = {"model": servers["llm_model"], "temperature": 0.3, "max_tokens": 1200,
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()}},
                {"type": "text", "text": build_prompt(cast, features)}]}]}
    try:
        out = http_json(servers["llm"].rstrip("/") + "/chat/completions", body, key, 900)
    except urllib.error.HTTPError as e:
        if e.code in (400, 401, 403, 404):  # wrong model, key or URL: no later panel will do better
            raise FatalError(f"LLM server refused the request: HTTP {e.code} {e.reason}")
        raise
    text = out["choices"][0]["message"]["content"]
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError(f"no JSON in the LLM reply: {text[:200]!r}")
    return json.loads(m.group(0))


def comfy_choices(comfy, node, field):
    """The values ComfyUI offers for one input of one node (e.g. its model files)."""
    try:
        d = http_json(f"{comfy}/object_info/{node}", timeout=60)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise SystemExit(f"ComfyUI {comfy}: {e}")
    if node not in d:
        raise SystemExit(f"ComfyUI {comfy} has no {node} node (custom node not installed?)")
    choices = d[node]["input"]["required"][field][0]
    return set(choices) if isinstance(choices, list) else set()


def lora_trigger(comfy, f):
    """The LoRA's own trigger phrase from its metadata, if it records one."""
    try:
        q = urllib.parse.urlencode({"filename": f})
        md = http_json(f"{comfy}/view_metadata/loras?{q}", timeout=60)
    except (urllib.error.URLError, OSError, ValueError):
        return ""
    if not isinstance(md, dict):
        return ""
    t = (md.get("modelspec.trigger_phrase") or md.get("trigger_words") or "").strip()
    if not t and str(md.get("modelspec.title", "")).startswith("("):  # e.g. "(phtreal, photorealistic:1.1), ..."
        t = md["modelspec.title"].split(")")[0].strip("(").rsplit(":", 1)[0]
    return t[:120]


def upload(comfy, img, name):
    buf = io.BytesIO()
    img.save(buf, "PNG")
    bnd = uuid.uuid4().hex
    body = (f"--{bnd}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{name}\"\r\n"
            "Content-Type: image/png\r\n\r\n").encode() + buf.getvalue() + \
        f"\r\n--{bnd}\r\nContent-Disposition: form-data; name=\"overwrite\"\r\n\r\ntrue\r\n--{bnd}--\r\n".encode()
    req = urllib.request.Request(comfy + "/upload/image", body, {"Content-Type": f"multipart/form-data; boundary={bnd}"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)["name"]


def loader_node(kind, name):
    gguf = name.endswith(".gguf")
    if kind == "unet":
        return ({"class_type": "UnetLoaderGGUF", "inputs": {"unet_name": name}} if gguf else
                {"class_type": "UNETLoader", "inputs": {"unet_name": name, "weight_dtype": "default"}})
    return ({"class_type": "CLIPLoaderGGUF", "inputs": {"clip_name": name, "type": "lumina2"}} if gguf else
            {"class_type": "CLIPLoader", "inputs": {"clip_name": name, "type": "lumina2"}})


def workflow(prompt, control_name, w, h, strength, kind, files, render_cfg, end=1.0, loras=()):
    """files: resolved file names {unet, text_encoder, vae, controlnet}."""
    g = {
        "1": loader_node("unet", files["unet"]),
        "2": loader_node("clip", files["text_encoder"]),
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": files["vae"]}},
        "4": {"class_type": "ModelSamplingAuraFlow", "inputs": {"model": ["1", 0], "shift": float(render_cfg["shift"])}},
        "5": {"class_type": "ModelPatchLoader", "inputs": {"name": files["controlnet"]}},
        "6": {"class_type": "LoadImage", "inputs": {"image": control_name}},
        "7": {"class_type": "ImageScale", "inputs": {"image": ["6", 0], "upscale_method": "lanczos", "width": w, "height": h, "crop": "disabled"}},
        "9": {"class_type": "ZImageFunControlnet", "inputs": {
            "model": ["4", 0], "model_patch": ["5", 0], "vae": ["3", 0],
            "strength": strength, "image": ["8", 0], "end_percent": end}},
        "10": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": prompt}},
        "11": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["10", 0]}},
        "12": {"class_type": "EmptySD3LatentImage", "inputs": {"width": w, "height": h, "batch_size": 1}},
        "13": {"class_type": "KSampler", "inputs": {
            "model": ["9", 0], "seed": int(render_cfg["seed"]), "steps": int(render_cfg["steps"]),
            "cfg": 1.0, "sampler_name": "euler", "scheduler": "simple", "positive": ["10", 0],
            "negative": ["11", 0], "latent_image": ["12", 0], "denoise": 1.0}},
        "14": {"class_type": "VAEDecode", "inputs": {"samples": ["13", 0], "vae": ["3", 0]}},
        "15": {"class_type": "SaveImage", "inputs": {"images": ["14", 0], "filename_prefix": "manga-photo/panel"}},
    }
    prev = "1"
    for i, (f, weight) in enumerate(loras):  # model -> LoRA 1 -> LoRA 2 ... -> sampling shift
        g[f"L{i}"] = {"class_type": "LoraLoaderModelOnly", "inputs": {"model": [prev, 0], "lora_name": f, "strength_model": weight}}
        prev = f"L{i}"
    g["4"]["inputs"]["model"] = [prev, 0]
    if kind == "canny":
        g["8"] = {"class_type": "Canny", "inputs": {"image": ["7", 0], "low_threshold": 0.3, "high_threshold": 0.6}}
    else:  # "lines": the manga's own ink, inverted to white lines on black like a line-art map
        g["8"] = {"class_type": "ImageInvert", "inputs": {"image": ["7", 0]}}
    return g


def render(comfy, graph, timeout=900):
    try:
        pid = http_json(comfy + "/prompt", {"prompt": graph, "client_id": "manga-photo"})["prompt_id"]
    except urllib.error.HTTPError as e:
        if e.code == 400:  # ComfyUI rejected the graph: the same graph fails for every panel
            raise FatalError(f"ComfyUI rejected the workflow: {e.read()[:600].decode('utf-8', 'replace')}")
        raise
    t0 = time.time()
    while True:
        time.sleep(1)
        h = http_json(f"{comfy}/history/{pid}", timeout=60)
        if pid in h:
            st = h[pid].get("status", {})
            if st.get("status_str") == "error":
                raise RuntimeError(json.dumps(st)[:800])
            for node in h[pid].get("outputs", {}).values():
                for im in node.get("images", []):
                    q = urllib.parse.urlencode({"filename": im["filename"], "subfolder": im["subfolder"], "type": im["type"]})
                    with urllib.request.urlopen(f"{comfy}/view?{q}", timeout=120) as r:
                        return Image.open(io.BytesIO(r.read())).convert("RGB"), time.time() - t0
        if time.time() - t0 > timeout:
            raise TimeoutError(pid)


# ======================================================================================
# Images
# ======================================================================================
def balloon_free(page, boxes, panels=(), grow=9):
    """White out each speech balloon whole, outline included, so the control image has no shape there.

    For each text box, flood-fill the white region around it (the balloon's inside) within the
    panel that holds it, so the fill can't run out into the gutters; grow it past the outline and
    paint it white. If the fill covers too much of the panel (borderless text on a white
    background), only the text box itself is blanked.

    Also returns the overlay mask used to lay the balloons back onto a rebuilt page: a found
    balloon whole, with its outline; for text with no balloon found, only its ink (plus a thin
    halo), so a sound effect's surrounding artwork doesn't come back as a rectangle."""
    bw = page.convert("L").point(lambda v: 255 if v > 200 else 0)
    ink = page.convert("L").point(lambda v: 255 if v < 110 else 0)
    mask = Image.new("L", page.size, 0)
    over = Image.new("L", page.size, 0)
    W, H = page.size
    for b in boxes:
        x0, y0, x1, y1 = [int(v) for v in b]
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        holder = next(([int(v) for v in pb] for pb in panels if pb[0] <= cx <= pb[2] and pb[1] <= cy <= pb[3]), [0, 0, W, H])
        px0, py0, px1, py1 = max(0, holder[0]), max(0, holder[1]), min(W, holder[2]), min(H, holder[3])
        if px1 <= px0 or py1 <= py0:
            continue
        crop = bw.crop((px0, py0, px1, py1))
        seeds = [(x - px0, y - py0) for y in range(y0, y1, max(1, (y1 - y0) // 6)) for x in range(x0, x1, max(1, (x1 - x0) // 6))
                 if px0 <= x < px1 and py0 <= y < py1 and crop.getpixel((x - px0, y - py0)) == 255]
        for sd in seeds:
            if crop.getpixel(sd) == 255:
                ImageDraw.floodfill(crop, sd, 128)
        region = crop.point(lambda v: 255 if v == 128 else 0)
        region = region.filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.MinFilter(9))
        if not seeds or region.histogram()[255] > 0.45 * crop.width * crop.height:
            region = Image.new("L", crop.size, 0)
            box = Image.new("L", crop.size, 0)
            ImageDraw.Draw(box).rectangle((x0 - px0 - 4, y0 - py0 - 4, x1 - px0 + 4, y1 - py0 + 4), fill=255)
            glyphs = ImageChops.multiply(ink.crop((px0, py0, px1, py1)), box).filter(ImageFilter.MaxFilter(5))
            over.paste(255, (px0, py0), glyphs)
        else:
            over.paste(255, (px0, py0), region.filter(ImageFilter.MaxFilter(11)))  # balloon + its outline
        ImageDraw.Draw(region).rectangle((x0 - px0 - 6, y0 - py0 - 6, x1 - px0 + 6, y1 - py0 + 6), fill=255)
        region = region.filter(ImageFilter.MaxFilter(2 * grow + 1))
        mask.paste(255, (px0, py0), region)
    out = page.copy()
    out.paste((255, 255, 255), (0, 0), mask)
    return out, over


def control_source(panel, kind):
    """The grey image the control is made from. "-smooth": median + slight blur first, so
    screen tone and hatching don't become edges."""
    gray = ImageOps.grayscale(panel)
    if kind.endswith("-smooth"):
        r = max(3, round(min(panel.size) / 250)) | 1
        gray = gray.filter(ImageFilter.MedianFilter(r)).filter(ImageFilter.GaussianBlur(r / 3))
    return gray.convert("RGB")


def assemble(page, mask, placed, scale, balloons=True):
    """Rebuild a page: the drawn page scaled up, each rendered panel pasted into its frame
    with a thin black border, then (optionally) the original balloons and text on top."""
    W, H = round(page.width * scale), round(page.height * scale)
    out = page.resize((W, H), Image.LANCZOS)
    dd = ImageDraw.Draw(out)
    bw = max(2, round(2 * scale))
    for (x0, y0, x1, y1), img in placed:
        box = [round(v * scale) for v in (x0, y0, x1, y1)]
        out.paste(img.resize((box[2] - box[0], box[3] - box[1]), Image.LANCZOS), box[:2])
        dd.rectangle(box, outline="black", width=bw)
    if balloons and placed:
        out.paste(page.resize((W, H), Image.LANCZOS), (0, 0), mask.resize((W, H)))
    return out


def gen_size(w, h, area=1024 * 1024):
    s = (area / (w * h)) ** 0.5
    return max(256, int(w * s) // 16 * 16), max(256, int(h * s) // 16 * 16)


def write_sheet(path, outs):
    th = 512
    ims = [im.resize((max(1, int(im.width * th / im.height)), th)) for _, im in outs]
    sheet = Image.new("RGB", (sum(i.width for i in ims) + 10 * len(ims), th + 24), "white")
    x, dd = 0, ImageDraw.Draw(sheet)
    for (label, _), im in zip(outs, ims):
        sheet.paste(im, (x, 24))
        dd.text((x + 4, 4), label, fill="black")
        x += im.width + 10
    sheet.save(path, quality=85)


def write_book(out_dir, cbz_path, order):
    """Every rebuilt page in the output folder (earlier runs' included), in reading order."""
    pages_dir = os.path.join(out_dir, "pages")
    built = sorted((f[:-4] for f in os.listdir(pages_dir) if f.endswith(".jpg")),
                   key=lambda p: order.get(p, len(order)))
    book = os.path.join(out_dir, os.path.splitext(os.path.basename(cbz_path))[0] + "-photo.cbz")
    with zipfile.ZipFile(book, "w", zipfile.ZIP_STORED) as z:
        for p in built:
            z.write(os.path.join(pages_dir, p + ".jpg"), p + ".jpg")
    return book, len(built)


# ======================================================================================
# The run
# ======================================================================================
class Run:
    def __init__(self, args, cfg, catalog):
        self.args, self.cfg = args, cfg
        self.servers, self.render_cfg = cfg["servers"], cfg["render"]
        self.comfy = self.servers["comfyui"].rstrip("/")
        key_file = self.servers.get("api_key_file")
        self.key = Path(key_file).read_text().strip() if key_file else ""
        m = cfg["models"]
        self.files = {"unet": resolve_model(self.render_cfg["model"], catalog),
                      "text_encoder": resolve_model(m["text_encoder"], catalog),
                      "vae": resolve_model(m["vae"], catalog),
                      "controlnet": resolve_model(m["controlnet"], catalog)}
        self.loras, self.features = load_loras(cfg["loras"], args.lora, catalog)
        self.failures = 0

    def preflight(self):
        """Fail before any LLM work if a server is down or ComfyUI lacks a file."""
        check_llm(self.servers, self.key)
        f = self.files
        unet_node = "UnetLoaderGGUF" if f["unet"].endswith(".gguf") else "UNETLoader"
        clip_node = "CLIPLoaderGGUF" if f["text_encoder"].endswith(".gguf") else "CLIPLoader"
        wanted = [(unet_node, "unet_name", f["unet"], "diffusion model"),
                  (clip_node, "clip_name", f["text_encoder"], "text encoder"),
                  ("VAELoader", "vae_name", f["vae"], "VAE"),
                  ("ModelPatchLoader", "name", f["controlnet"], "ControlNet (model_patches)")]
        wanted += [("LoraLoaderModelOnly", "lora_name", lora["file"], "LoRA") for lora in self.loras]
        cache = {}
        for node, field, name, what in wanted:
            if (node, field) not in cache:
                cache[node, field] = comfy_choices(self.comfy, node, field)
            if name not in cache[node, field]:
                raise SystemExit(f"ComfyUI {self.comfy} has no {what} {name!r}")
        for lora in self.loras:
            if lora.get("trigger") is None:
                lora["trigger"] = lora_trigger(self.comfy, lora["file"])

    def note_failure(self, tag, what, err):
        print(f"{tag}: {what} failed: {err!r}", file=sys.stderr)
        self.failures += 1
        if self.failures >= 3:
            raise FatalError(f"three panels in a row failed; last: {what}: {err!r}")

    def panel_prompt(self, tag, pdir, panel, cast):
        pj = os.path.join(pdir, "prompt.json")
        if os.path.exists(pj):  # resume: reuse the earlier answer (the gate still judges it)
            try:
                with open(pj) as f:
                    return json.load(f)
            except ValueError:
                pass
        t0 = time.time()
        try:
            pr = llm_prompt(self.servers, self.key, panel, cast, self.features)
        except FatalError:
            raise
        except Exception as e:  # one panel's failure is reported; the run goes on
            self.note_failure(tag, "prompt", e)
            return None
        self.failures = 0
        pr["llm_seconds"] = round(time.time() - t0, 1)
        with open(pj, "w") as f:
            json.dump(pr, f, indent=2, ensure_ascii=False)
        return pr

    def do_panel(self, tag, pdir, orig, panel, cast, log):
        """Render one panel; return its chosen render, or None if it stays as drawn."""
        pr = self.panel_prompt(tag, pdir, panel, cast)
        if pr is None:
            return None
        # CONTENT GATE: nothing below this line runs for a refused panel.
        refusal = content_gate(pr)
        if refusal:
            print(f"{tag}: refused by content gate ({refusal})", file=sys.stderr)
            return None
        chosen = choose_loras(pr, self.loras)
        prompt = ", ".join([pr["prompt"].strip().rstrip(".")] + [lo["trigger"] for lo, _ in chosen if lo.get("trigger")])
        pr["loras_applied"] = [{"model": lo["model"], "file": lo["file"], "weight": lo["weight"], "why": why} for lo, why in chosen]
        pr["final_prompt"] = prompt
        with open(os.path.join(pdir, "prompt.json"), "w") as f:
            json.dump(pr, f, indent=2, ensure_ascii=False)
        lora_args = [(lo["file"], lo["weight"]) for lo, _ in chosen]
        lora_tag = " +" + "+".join(os.path.splitext(lo["file"])[0][-14:] for lo, _ in chosen) if chosen else ""
        if chosen:
            print(f"{tag}: LoRAs " + ", ".join(f"{lo['model']}@{lo['weight']} ({why})" for lo, why in chosen), file=sys.stderr)
        w, h = gen_size(*panel.size)
        outs = [("original", orig)]
        uploaded = {}
        for kind in self.render_cfg["controls"]:
            base = kind.removesuffix("-smooth")
            for s in self.render_cfg["strengths"]:
                for e in self.render_cfg["ends"]:
                    fn = os.path.join(pdir, f"{kind}-{s}-end{e}.png")
                    if os.path.exists(fn):  # resume
                        outs.append((f"{kind} {s} end {e}{lora_tag}", Image.open(fn).convert("RGB")))
                        continue
                    try:
                        if kind not in uploaded:
                            uploaded[kind] = upload(self.comfy, control_source(panel, kind), f"mp-{tag}-{kind}.png")
                        img, dt = render(self.comfy, workflow(prompt, uploaded[kind], w, h, float(s), base, self.files,
                                                              self.render_cfg, float(e), lora_args))
                    except FatalError:
                        raise
                    except Exception as ex:  # reported; the run goes on
                        self.note_failure(tag, "render", ex)
                        continue
                    self.failures = 0
                    img.save(fn)
                    outs.append((f"{kind} {s} end {e}{lora_tag}", img))
                    log.append({"panel": tag, "control": kind, "strength": s, "end": e, "seconds": round(dt, 1),
                                "size": [w, h], "model": self.files["unet"], "loras": pr["loras_applied"]})
                    print(f"{tag}: {kind} {s} end {e} {dt:.0f}s {w}x{h}", file=sys.stderr)
        if len(outs) > 2:
            write_sheet(os.path.join(self.args.out, f"sheet-{tag}.jpg"), outs)
        return outs[1][1] if len(outs) > 1 else None

    def run(self):
        a = self.args
        looks, on_page = load_screenplay(a.screenplay)
        with open(a.magi) as f:
            doc = json.load(f)
            # A .magiv sidecar wraps the page records in a document; magi.json is the bare list.
            magi = {str(r["page"]): r for r in (doc["pages"] if isinstance(doc, dict) else doc)}
        zf = zipfile.ZipFile(a.cbz)
        names = {page_label(n): n for n in list_pages(zf)}
        if a.pages == "all":
            pages = [p for p in names if p in magi]
        else:
            pages = a.pages.split(",")
            missing = [p for p in pages if p not in names or p not in magi]
            if missing:
                raise SystemExit(f"pages not in the book or the Magi file: {', '.join(missing)}")
        only = {int(x) for x in a.panels.split(",")} if a.panels else None
        for d in ("panels", "pages"):
            os.makedirs(os.path.join(a.out, d), exist_ok=True)
        with open(os.path.join(a.out, "run-config.json"), "w") as f:
            json.dump({"config": self.cfg, "files": self.files, "loras": self.loras}, f, indent=2)
        order = {p: k for k, p in enumerate(names)}
        log, t_run = [], time.time()
        try:
            for n_pg, pg in enumerate(pages, 1):
                page = Image.open(io.BytesIO(zf.read(names[pg]))).convert("RGB")
                rec = magi[pg]
                panels = rec.get("detections", {}).get("panels") or []
                texts = (rec.get("detections", {}).get("texts") or []) + ((rec.get("ocr") or {}).get("bboxes") or [])
                cast = "\n".join(f"- {n}: {looks[n]}" for n in sorted(on_page.get(pg, set())) if n in looks) or "(none known)"
                clean, bmask = balloon_free(page, texts, panels)
                placed = []
                for i, b in enumerate(panels):
                    x0, y0, x1, y1 = [int(v) for v in b]
                    if (x1 - x0) * (y1 - y0) < float(self.render_cfg["min_panel_frac"]) * page.width * page.height:
                        continue
                    if only and i + 1 not in only:
                        continue
                    tag = f"{pg}-p{i + 1}"
                    pdir = os.path.join(a.out, tag)
                    os.makedirs(pdir, exist_ok=True)
                    orig, panel = page.crop((x0, y0, x1, y1)), clean.crop((x0, y0, x1, y1))
                    orig.save(os.path.join(pdir, "original.png"))
                    panel.save(os.path.join(pdir, "clean.png"))
                    img = self.do_panel(tag, pdir, orig, panel, cast, log)
                    if img is not None:
                        img.save(os.path.join(a.out, "panels", f"{tag}.png"))
                        placed.append(((x0, y0, x1, y1), img))
                assemble(page, bmask, placed, float(self.render_cfg["page_scale"]), bool(self.render_cfg["balloons"])).save(
                    os.path.join(a.out, "pages", f"{pg}.jpg"), quality=92)
                el = time.time() - t_run
                print(f"page {pg} rebuilt ({len(placed)} panels rendered) [{n_pg}/{len(pages)}, "
                      f"{el / 60:.0f} min so far, ~{el / n_pg * (len(pages) - n_pg) / 60:.0f} min left]", file=sys.stderr)
        except FatalError as e:
            raise SystemExit(f"stopped: {e}\nRerun the same command to resume once it's fixed.")
        finally:
            with open(os.path.join(a.out, "renders.jsonl"), "a") as f:
                for entry in log:
                    f.write(json.dumps(entry) + "\n")
            if os.path.isdir(os.path.join(a.out, "pages")):
                book, n = write_book(a.out, a.cbz, order)
                print(f"wrote {book} ({n} pages)", file=sys.stderr)


def floats(text):
    return [float(x) for x in text.split(",")]


def parse_args(argv):
    ap = argparse.ArgumentParser(prog="manga-photo", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="See the top of manga_photo.py (or --help-config) for the config file format.")
    ap.add_argument("cbz", nargs="?", help="the book (CBZ)")
    ap.add_argument("-o", "--out", help="output folder")
    ap.add_argument("--work", help="build-cbz-summary's work folder for the book (default: found from the book's path)")
    ap.add_argument("--magi", help="Magiv3 output for the book (JSON); default: .magiv/BOOK.json beside the "
                                   "book, else the work folder's magi.json")
    ap.add_argument("--screenplay", help="screenplay folder or build-cbz-summary --json file, for each character's "
                                         "look; default: the work folder")
    ap.add_argument("--pages", default="all", help='comma-separated page labels, or "all" (default)')
    ap.add_argument("--panels", help="only these panel numbers (1-based), e.g. 2,4")
    ap.add_argument("--config", action="append", default=[], metavar="FILE", help="TOML config file; repeatable, later wins")
    g = ap.add_argument_group("overrides (each beats every config file)")
    g.add_argument("--comfyui", help="servers.comfyui")
    g.add_argument("--llm", help="servers.llm")
    g.add_argument("--llm-model", help="servers.llm_model")
    g.add_argument("--api-key-file", help="servers.api_key_file")
    g.add_argument("--model", help="render.model: diffusion model, a catalog name or file")
    g.add_argument("--lora", action="append", default=[], metavar="NAME:WEIGHT", help="add an always-on LoRA; repeatable")
    g.add_argument("--controls", help="render.controls, comma-separated")
    g.add_argument("--strengths", type=floats, help="render.strengths, comma-separated")
    g.add_argument("--ends", type=floats, help="render.ends, comma-separated")
    g.add_argument("--seed", type=int, help="render.seed")
    g.add_argument("--min-panel-frac", type=float, help="render.min_panel_frac")
    g.add_argument("--page-scale", type=float, help="render.page_scale")
    g.add_argument("--no-balloons", action="store_true", help="render.balloons = false")
    ap.add_argument("--list-models", nargs="?", const="", metavar="TEXT", help="list catalog names (containing TEXT) and exit")
    ap.add_argument("--show-config", action="store_true", help="print the merged configuration and exit")
    ap.add_argument("--help-config", action="store_true", help="print the config file format and exit")
    return ap, ap.parse_args(argv)


def apply_overrides(cfg, a):
    for key, val in [("comfyui", a.comfyui), ("llm", a.llm), ("llm_model", a.llm_model), ("api_key_file", a.api_key_file)]:
        if val is not None:
            cfg["servers"][key] = val
    for key, val in [("model", a.model), ("controls", a.controls.split(",") if a.controls else None),
                     ("strengths", a.strengths), ("ends", a.ends), ("seed", a.seed),
                     ("min_panel_frac", a.min_panel_frac), ("page_scale", a.page_scale)]:
        if val is not None:
            cfg["render"][key] = val
    if a.no_balloons:
        cfg["render"]["balloons"] = False
    bad = [c for c in cfg["render"]["controls"] if c.removesuffix("-smooth") not in ("canny", "lines")]
    if bad:
        raise SystemExit(f"unknown controls {bad}: use canny, lines, canny-smooth or lines-smooth")
    return cfg


def main(argv=None):
    ap, a = parse_args(sys.argv[1:] if argv is None else argv)
    if a.help_config:
        print(__doc__[__doc__.index("Configuration:"):])
        return
    cfg = apply_overrides(load_config(a.config), a)
    catalog = load_catalog(cfg["models"]["catalog"])
    if a.list_models is not None:
        for name in sorted(catalog):
            if a.list_models.lower() in name.lower():
                e = catalog[name]
                print(f"{name}\t{e['file']}\t{','.join(e.get('paths', []))}")
        return
    if a.show_config:
        print(json.dumps(cfg, indent=2))
        return
    if not (a.cbz and a.out):
        ap.error("the book and -o/--out are required")
    if not os.path.isfile(a.cbz):
        raise SystemExit(f"not a file: {a.cbz}")
    find_inputs(a)
    os.makedirs(a.out, exist_ok=True)
    run = Run(a, cfg, catalog)
    run.preflight()
    run.run()


if __name__ == "__main__":
    main()
