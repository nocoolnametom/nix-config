"""OpenAI-style video generation API in front of one or more ComfyUI servers.

Serves the job-based video API that OpenAI publishes (and LiteLLM and Open
WebUI follow):

  GET  /v1/models                  the configured video models
  POST /v1/videos                  start a job (multipart form or JSON:
                                   model, prompt, seconds, size, and an
                                   optional input_reference start image)
  GET  /v1/videos/{id}             the job: queued, in_progress, completed
                                   or failed
  GET  /v1/videos/{id}/content     the finished video

Each model is a ComfyUI workflow in API format for text-to-video, a second
one used when a start image is given, or both. These placeholders, as whole
string values, are filled in per request: %PROMPT%, %SEED%, %WIDTH%,
%HEIGHT%, %FRAMES%, %FPS%, %PREFIX% and (image workflow) %IMAGE%. A model's
"substitutions" fill in any others it uses (model files, sampler settings).
A model's "imageModel" names another model that takes its requests that come
with a start image.

Long videos are chains of segments. A video up to the model's "maxSeconds"
is one segment; a longer one (up to "maxChainedSeconds") is split into
segments of about "segmentSeconds", each starting from the last frame of the
one before (so later segments use the image workflow), and joined with
ffmpeg into one video. A prompt may give each part of a chain its own beat:
lines starting "[1]", "[2]", ... are the beats, and any text before the
first is said in every segment. Each beat gets a segment of its own (more
beats than the length needs make more, shorter segments); fewer beats than
segments are spread evenly over them.

A model's "promptLoras" add LoRAs by what a segment's prompt (the shared
text plus its beat) asks for, so a LoRA the shared text calls for applies to
every part of a chain, and one a beat calls for only to that part: the
first rule with a "match" regex (case-insensitive) found in it puts a
LoraLoaderModelOnly for each of its "loras" (slot -> file) in front of the
model input of the node "loraNodes" names for that slot, and starts the
prompt with the rule's "trigger" word if the prompt lacks it.

A model's "promptSuffix" is appended to every prompt it renders.

Jobs wait in this service's own queue: whenever one of the ComfyUI servers
("comfyuiUrls") has nothing queued or running, it gets the next segment that
is ready, from the oldest job, earlier servers first. A server that can't be
reached is skipped; one that rejects the workflow (say, lacking a model file)
is not offered that job again. Servers in "overflowUrls" (a slower machine
with other work to do) only get a segment that has waited "overflowAfterMinutes"
(default 30) for one of those,
and the rest of a chain it started; once an overflow server has nothing more
to do, it is told to unload its models (ComfyUI's /free) to give the memory back.
Jobs, their segments and the finished videos
are kept in the state directory ("stateDir", or systemd's STATE_DIRECTORY),
so they survive a restart; finished ones are deleted after "keepHours".
Standard library only, plus ffmpeg on PATH for chains.

Usage: comfyui-video-api <config.json>
"""

import email.parser
import email.policy
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VIDEO_EXTENSIONS = {".mp4": "video/mp4", ".webm": "video/webm", ".mkv": "video/x-matroska", ".mov": "video/quicktime"}
IMAGE_EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}


class ApiError(Exception):
    def __init__(self, status, message, code="invalid_request_error"):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


def load_config(path):
    with open(path) as f:
        config = json.load(f)
    models = {}
    for model_id, model in config["models"].items():
        workflow = image_workflow = None
        if model.get("workflow"):
            with open(model["workflow"]) as f:
                workflow = json.load(f)
        if model.get("imageWorkflow"):
            with open(model["imageWorkflow"]) as f:
                image_workflow = json.load(f)
        if workflow is None and image_workflow is None:
            sys.exit(f"model {model_id!r} has neither a workflow nor an imageWorkflow")
        models[model_id] = {**model, "workflow": workflow, "imageWorkflow": image_workflow}
    config["models"] = models
    config["comfyuiUrls"] = [u.rstrip("/") for u in config["comfyuiUrls"]]
    if not config["comfyuiUrls"]:
        sys.exit("comfyuiUrls is empty")
    config["overflowUrls"] = [u.rstrip("/") for u in config.get("overflowUrls") or []]
    config["stateDir"] = config.get("stateDir") or os.environ.get("STATE_DIRECTORY", "").split(":")[0] or "state"
    return config


def log(message):
    print(message, file=sys.stderr, flush=True)


# --- ComfyUI client ----------------------------------------------------------


class Unreachable(ApiError):
    def __init__(self, server, error):
        super().__init__(502, f"Cannot reach ComfyUI at {server}: {error}", "upstream_error")


def comfy_request(server, path, data=None, headers=None, timeout=60):
    req = urllib.request.Request(server + path, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(), r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:2000]
        raise ApiError(502, f"ComfyUI at {server} returned {e.code} for {path}: {detail}", "upstream_error")
    except (urllib.error.URLError, OSError) as e:
        raise Unreachable(server, e)


def comfy_json(server, path, payload=None, timeout=60):
    data = None if payload is None else json.dumps(payload).encode()
    headers = {} if payload is None else {"Content-Type": "application/json"}
    body, _ = comfy_request(server, path, data, headers, timeout)
    return json.loads(body)


def multipart(fields, files):
    """Encode a multipart/form-data body; files are (name, filename, bytes, content_type)."""
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    for name, filename, content, content_type in files:
        head = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        )
        parts.extend([head.encode(), content, b"\r\n"])
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def upload_image(server, content, content_type):
    ext = IMAGE_EXTENSIONS.get(content_type, ".png")
    body, ctype = multipart(
        {"type": "input", "overwrite": "true"},
        [("image", f"video-api-{uuid.uuid4().hex}{ext}", content, content_type or "image/png")],
    )
    result, _ = comfy_request(server, "/upload/image", body, {"Content-Type": ctype})
    result = json.loads(result)
    name = result["name"]
    return f"{result['subfolder']}/{name}" if result.get("subfolder") else name


def output_file(entry):
    """The first video file a finished ComfyUI prompt wrote."""
    for node in (entry.get("outputs") or {}).values():
        for key in ("videos", "gifs", "images"):
            for item in node.get(key) or []:
                ext = os.path.splitext(item.get("filename", ""))[1].lower()
                if ext in VIDEO_EXTENSIONS:
                    return item
    return None


# --- requests ----------------------------------------------------------------


def image_size(data):
    """(width, height) of a PNG or JPEG, or None."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                return None
            segment = data[i:i + 9]
            marker, length = segment[1], int.from_bytes(segment[2:4], "big")
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                return int.from_bytes(segment[7:9], "big"), int.from_bytes(segment[5:7], "big")
            i += 2 + length
    return None


def parse_size(value, model):
    multiple = int(model.get("sizeMultiple", 32))
    max_side = int(model.get("maxSide", 1280))
    try:
        w, h = (int(v) for v in str(value).lower().split("x"))
    except ValueError:
        raise ApiError(400, f"size must be WIDTHxHEIGHT, got {value!r}")
    # Larger requests keep their shape but shrink to the model's pixel budget.
    budget = model.get("maxPixels")
    if budget and w * h > budget:
        scale = math.sqrt(budget / (w * h))
        w, h = w * scale, h * scale
    # Then to the sides' limit, still keeping the shape.
    if max(w, h) > max_side:
        scale = max_side / max(w, h)
        w, h = w * scale, h * scale

    def fit(v):
        return max(multiple, int(v // multiple) * multiple)

    return fit(w), fit(h)


def frames_for(seconds, model):
    fps = int(model.get("fps", 24))
    step = int(model.get("frameMultiple", 4))
    # Video models want step*k + 1 frames (the first frame plus whole chunks).
    return max(1, round(seconds * fps / step)) * step + 1


# "[1]" at the start of the prompt or a line, or after a space (models write them inline too).
BEAT = re.compile(r"(?:^|(?<=\s))\[(\d+)\][ \t]*", re.MULTILINE)


def split_beats(prompt):
    """(text said in every segment, [beat, ...]) of a prompt; no beats when it has no [n] lines."""
    marks = list(BEAT.finditer(prompt))
    if not marks:
        return prompt.strip(), []
    shared = prompt[:marks[0].start()].strip()
    beats = [prompt[m.end():(marks[i + 1].start() if i + 1 < len(marks) else len(prompt))].strip()
             for i, m in enumerate(marks)]
    return shared, [b for b in beats if b]


def plan_segments(prompt, seconds, model):
    """[(prompt, seconds)] for each segment of a request."""
    shared, beats = split_beats(prompt)
    longest = float(model.get("maxSeconds", 5))
    # Later parts of a chain start from an image.
    can_chain = model.get("imageWorkflow") is not None
    chained = float(model.get("maxChainedSeconds") or longest) if can_chain else longest
    if seconds > chained:
        # Refused, not shortened: clients such as Open WebUI don't pass the
        # job's real length on, so a chat model would report what it asked for.
        raise ApiError(400, f"this model makes videos of at most {chained:g} seconds; ask for {chained:g} or fewer")
    if chained <= longest:
        # No chains: the beats play out in one piece.
        return [(" ".join([shared, *beats]).strip(), seconds)]
    if seconds <= longest and len(beats) < 2:
        count = 1
    else:
        count = max(math.ceil(seconds / float(model.get("segmentSeconds") or longest)), len(beats))
    each = seconds / count
    if each > longest:
        raise ApiError(400, f"{len(beats)} beats over {seconds:g} seconds makes parts longer than {longest:g} seconds")
    if not beats:
        return [(shared, each)] * count
    return [(f"{shared}\n{beats[i * len(beats) // count]}".strip(), each) for i in range(count)]


def prompt_lora_rule(model, prompt):
    """The first of the model's promptLoras whose match is in the prompt, if any."""
    for rule in model.get("promptLoras", []):
        if any(re.search(pattern, prompt, re.IGNORECASE) for pattern in rule["match"]):
            return rule
    return None


def finish_prompt(model, prompt):
    """The prompt as rendered, and the LoRA rule it calls for (or None)."""
    rule = prompt_lora_rule(model, prompt)
    if rule:
        trigger = rule.get("trigger")
        if trigger and trigger.lower() not in prompt.lower():
            prompt = f"{trigger}, {prompt}"
    if model.get("promptSuffix"):
        prompt = f"{prompt.rstrip()} {model['promptSuffix']}"
    return prompt, ({"loras": rule["loras"], "strength": rule.get("strength", 1.0)} if rule else None)


def add_loras(graph, model, rule):
    """Put the rule's LoRAs in front of the model input of each slot's node."""
    for slot, lora in sorted(rule["loras"].items()):
        target = graph[model["loraNodes"][slot]]["inputs"]
        node_id = f"prompt-lora-{slot}"
        graph[node_id] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"model": target["model"], "lora_name": lora, "strength_model": rule["strength"]},
        }
        target["model"] = [node_id, 0]
    return graph


def fill(node, values):
    if isinstance(node, dict):
        return {k: fill(v, values) for k, v in node.items()}
    if isinstance(node, list):
        return [fill(v, values) for v in node]
    if isinstance(node, str) and node in values:
        return values[node]
    return node


def read_form(handler):
    """Fields and files of a multipart or JSON request body."""
    length = int(handler.headers.get("Content-Length") or 0)
    raw = handler.rfile.read(length)
    ctype = handler.headers.get("Content-Type", "")
    if ctype.startswith("application/json"):
        data = json.loads(raw or b"{}")
        return {k: v for k, v in data.items() if not isinstance(v, (dict, list))}, {}
    if not ctype.startswith("multipart/form-data"):
        raise ApiError(415, "send multipart/form-data or application/json")
    msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
        f"Content-Type: {ctype}\r\n\r\n".encode() + raw
    )
    fields, files = {}, {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        if part.get_filename():
            files[name] = (part.get_payload(decode=True), part.get_content_type())
        else:
            fields[name] = part.get_payload(decode=True).decode("utf-8", "replace")
    return fields, files


# --- jobs --------------------------------------------------------------------


class Store:
    """Jobs, each a directory under <stateDir>/jobs holding job.json and its files."""

    def __init__(self, root):
        self.root = os.path.join(root, "jobs")
        os.makedirs(self.root, exist_ok=True)
        self.lock = threading.RLock()
        self.jobs = {}
        for job_id in os.listdir(self.root):
            try:
                with open(self.file(job_id, "job.json")) as f:
                    self.jobs[job_id] = json.load(f)
            except (OSError, ValueError) as e:
                log(f"dropping unreadable job {job_id}: {e}")
                shutil.rmtree(os.path.join(self.root, job_id), ignore_errors=True)

    def file(self, job_id, name):
        return os.path.join(self.root, job_id, name)

    def save(self, job):
        with self.lock:
            self.jobs[job["id"]] = job
            path = self.file(job["id"], "job.json")
            with open(path + ".tmp", "w") as f:
                json.dump(job, f)
            os.replace(path + ".tmp", path)

    def add(self, job, image):
        os.makedirs(os.path.join(self.root, job["id"]))
        if image:
            with open(self.file(job["id"], job["image"]), "wb") as f:
                f.write(image)
        self.save(job)

    def get(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            return json.loads(json.dumps(job)) if job else None

    def all(self):
        with self.lock:
            return [json.loads(json.dumps(j)) for j in self.jobs.values()]

    def remove(self, job_id):
        with self.lock:
            self.jobs.pop(job_id, None)
            shutil.rmtree(os.path.join(self.root, job_id), ignore_errors=True)


def create_video(config, store, fields, files):
    models = config["models"]
    model_id = fields.get("model") or config.get("defaultModel") or next(iter(models))
    model = models.get(model_id)
    if model is None:
        raise ApiError(404, f"unknown model {model_id!r}; available: {', '.join(models)}", "model_not_found")
    image = files.get("input_reference")
    if image and model.get("imageModel"):
        # Requests with a start image go to the model named for them.
        model_id = model["imageModel"]
        model = models[model_id]
    prompt = (fields.get("prompt") or "").strip()
    if not prompt:
        raise ApiError(400, "prompt is required")
    if image and model["imageWorkflow"] is None:
        raise ApiError(400, f"model {model_id!r} does not take a start image")
    if not image and model["workflow"] is None:
        raise ApiError(400, f"model {model_id!r} only makes videos from a start image; send one as input_reference")

    seconds = fields.get("seconds") or fields.get("duration") or model.get("defaultSeconds", 5)
    try:
        seconds = float(seconds)
    except ValueError:
        raise ApiError(400, f"seconds must be a number, got {seconds!r}")
    size = fields.get("size")
    if not size and image and image_size(image[0]):
        size = "%dx%d" % image_size(image[0])  # the start image's shape
    width, height = parse_size(size or model.get("defaultSize", "832x480"), model)

    segments = []
    for text, length in plan_segments(prompt, seconds, model):
        text, rule = finish_prompt(model, text)
        segments.append({"prompt": text, "rule": rule, "frames": frames_for(length, model), "status": "pending"})
    segments[0]["readySince"] = time.time()
    fps = int(model.get("fps", 24))
    total = sum(s["frames"] - 1 for s in segments) + 1
    job = {
        "id": f"video_{uuid.uuid4().hex}",
        "object": "video",
        "model": model_id,
        "status": "queued",
        "created_at": int(time.time()),
        "submitted": time.time_ns(),  # orders jobs started in the same second
        "seconds": f"{(total - 1) / fps:g}",
        "size": f"{width}x{height}",
        "width": width,
        "height": height,
        "fps": fps,
        "image": ("start" + IMAGE_EXTENSIONS.get(image[1], ".png")) if image else None,
        "imageType": image[1] if image else None,
        "segments": segments,
    }
    store.add(job, image[0] if image else None)
    log(f"{model_id}: job {job['id']}, {len(segments)} segment(s), {job['seconds']} s")
    return public(job)


def public(job):
    """A job as clients see it."""
    keep = ("id", "object", "model", "status", "created_at", "completed_at", "seconds", "size", "error")
    view = {k: job[k] for k in keep if k in job}
    segments = job["segments"]
    done = sum(s["status"] == "done" for s in segments)
    running = any(s["status"] == "running" for s in segments)
    view["progress"] = 100 if job["status"] == "completed" else int(100 * (done + 0.5 * running) / len(segments))
    return view


# --- scheduler ---------------------------------------------------------------


def ffmpeg(*args):
    result = subprocess.run(["ffmpeg", "-loglevel", "error", "-y", *args], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr.strip()[-500:]}")


class Scheduler:
    def __init__(self, config, store, interval=5):
        self.config = config
        self.store = store
        self.interval = interval
        # Overflow servers to unload once idle: all of them at start, in case
        # this service restarted while one still held the models.
        self.finished_on = set(config["overflowUrls"])

    def servers(self):
        return self.config["comfyuiUrls"] + self.config["overflowUrls"]

    def run(self):
        while True:
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 - keep scheduling whatever one tick hit
                log(f"scheduler: {e!r}")
            time.sleep(self.interval)

    def tick(self):
        busy = set()
        for job in self.store.all():
            if job["status"] != "in_progress":
                continue
            for index, segment in enumerate(job["segments"]):
                if segment["status"] == "running":
                    if self.check(job, index):
                        busy.add(segment["server"])
        self.dispatch(busy)
        self.cleanup()

    def fail(self, job, message):
        log(f"job {job['id']} failed: {message}")
        job.update(status="failed", error={"code": "generation_failed", "message": message},
                   completed_at=int(time.time()))
        self.store.save(job)

    def check(self, job, index):
        """Follow a running segment; True while it still occupies its server."""
        segment = job["segments"][index]
        server, prompt_id = segment["server"], segment["promptId"]
        try:
            entry = comfy_json(server, f"/history/{urllib.parse.quote(prompt_id)}").get(prompt_id)
            if not entry:
                queue = comfy_json(server, "/queue")
                items = (queue.get("queue_running") or []) + (queue.get("queue_pending") or [])
                if any(item[1] == prompt_id for item in items):
                    return True
                # Neither queued nor finished: ComfyUI restarted and lost it.
                segment["missing"] = segment.get("missing", 0) + 1
                if segment["missing"] >= 3:
                    log(f"job {job['id']} segment {index + 1}: lost by {server}; queued again")
                    segment.update(status="pending", server=None, promptId=None, missing=0, readySince=time.time())
                self.store.save(job)
                return False
        except Unreachable:
            return True  # can't tell; leave the server to it
        status = entry.get("status") or {}
        if status.get("status_str") == "error":
            message = "ComfyUI failed to run the workflow"
            for kind, data in status.get("messages") or []:
                if kind == "execution_error":
                    message = f"{data.get('node_type', 'a node')}: {data.get('exception_message', '').strip()}"
            self.fail(job, message)
            return False
        if not status.get("completed"):
            return True
        item = output_file(entry)
        if item is None:
            self.fail(job, "the workflow saved no video")
            return False
        query = urllib.parse.urlencode(
            {"filename": item["filename"], "subfolder": item.get("subfolder", ""), "type": item.get("type", "output")}
        )
        body, _ = comfy_request(server, f"/view?{query}", timeout=300)
        name = f"segment-{index + 1}{os.path.splitext(item['filename'])[1].lower()}"
        with open(self.store.file(job["id"], name), "wb") as f:
            f.write(body)
        segment.update(status="done", file=name)
        self.finished_on.add(server)
        log(f"job {job['id']} segment {index + 1}/{len(job['segments'])} done on {server}")
        try:
            if index + 1 < len(job["segments"]):
                job["segments"][index + 1]["readySince"] = time.time()
                ffmpeg("-sseof", "-0.5", "-i", self.store.file(job["id"], name), "-update", "1",
                       self.store.file(job["id"], f"last-{index + 1}.png"))
                self.store.save(job)
            else:
                self.finish(job)
        except RuntimeError as e:
            self.fail(job, str(e))
        return False

    def finish(self, job):
        files = [self.store.file(job["id"], s["file"]) for s in job["segments"]]
        if len(files) == 1:
            job["result"] = job["segments"][0]["file"]
        else:
            # Each later segment starts on the frame the one before ended on: drop that copy.
            inputs, chains = [], []
            for i, path in enumerate(files):
                inputs += ["-i", path]
                chains.append(f"[{i}:v]trim=start_frame=1,setpts=PTS-STARTPTS[v{i}]" if i else f"[0:v]setpts=PTS-STARTPTS[v{i}]")
            graph = ";".join(chains) + ";" + "".join(f"[v{i}]" for i in range(len(files))) + f"concat=n={len(files)}:v=1[out]"
            ffmpeg(*inputs, "-filter_complex", graph, "-map", "[out]", "-r", str(job["fps"]), "-c:v", "libx264",
                   "-crf", "17", "-pix_fmt", "yuv420p", "-movflags", "+faststart", self.store.file(job["id"], "video.mp4"))
            job["result"] = "video.mp4"
        job.update(status="completed", completed_at=int(time.time()))
        self.store.save(job)
        log(f"job {job['id']} completed")

    def ready(self):
        """(job, segment index) of every segment that can start, oldest job first."""
        found = []
        for job in sorted(self.store.all(), key=lambda j: j["submitted"]):
            if job["status"] in ("completed", "failed"):
                continue
            for index, segment in enumerate(job["segments"]):
                if segment["status"] == "pending":
                    if index == 0 or job["segments"][index - 1]["status"] == "done":
                        found.append((job, index))
                    break
        return found

    def dispatch(self, busy):
        ready = self.ready()
        overflow_wait = 60 * float(self.config.get("overflowAfterMinutes", 30))
        for server in self.servers():
            overflow = server in self.config["overflowUrls"]
            if server in busy or not (ready or (overflow and server in self.finished_on)):
                continue
            try:
                queue = comfy_json(server, "/queue", timeout=5)
            except ApiError:
                continue
            if queue.get("queue_running") or queue.get("queue_pending"):
                continue  # busy with someone else's work
            for job, index in ready:
                segment = job["segments"][index]
                if server in segment.get("rejectedBy", []):
                    continue
                # Older jobs have no readySince: count from when they were made. A chain
                # the overflow server is already part way through needs no wait.
                waited = time.time() - segment.get("readySince", job["created_at"])
                carries_on = index > 0 and job["segments"][index - 1].get("server") == server
                if overflow and waited < overflow_wait and not carries_on:
                    continue
                ready.remove((job, index))
                self.start(job, index, server)
                break
            else:
                if overflow and server in self.finished_on:
                    self.unload(server)

    def unload(self, server):
        """Have an idle overflow server drop its models, so its memory goes back to its own work."""
        try:
            comfy_json(server, "/free", {"unload_models": True, "free_memory": True}, timeout=30)
        except ApiError as e:
            return log(f"could not unload {server}: {e.message}")
        except ValueError:
            pass  # ComfyUI answers /free with an empty body
        self.finished_on.discard(server)
        log(f"{server} idle: models unloaded")

    def start(self, job, index, server):
        model = self.config["models"].get(job["model"])
        segment = job["segments"][index]
        if model is None:
            return self.fail(job, f"model {job['model']!r} is no longer configured")
        if index == 0 and job["image"]:
            with open(self.store.file(job["id"], job["image"]), "rb") as f:
                image = (f.read(), job["imageType"])
        elif index > 0:
            with open(self.store.file(job["id"], f"last-{index}.png"), "rb") as f:
                image = (f.read(), "image/png")
        else:
            image = None
        values = {
            # The model's own fixed placeholders (model files, sampler settings).
            **model.get("substitutions", {}),
            "%PROMPT%": segment["prompt"],
            "%SEED%": random.randint(0, 2**53),
            "%WIDTH%": job["width"],
            "%HEIGHT%": job["height"],
            "%FRAMES%": segment["frames"],
            "%FPS%": job["fps"],
            "%PREFIX%": self.config.get("outputPrefix", "video/api") + "-" + job["model"],
        }
        try:
            if image:
                values["%IMAGE%"] = upload_image(server, *image)
            graph = fill(model["imageWorkflow"] if image else model["workflow"], values)
            if segment["rule"]:
                add_loras(graph, model, segment["rule"])
            result = comfy_json(server, "/prompt", {"prompt": graph, "client_id": "comfyui-video-api"})
            if result.get("node_errors"):
                raise ApiError(400, f"ComfyUI at {server} rejected the workflow: {json.dumps(result['node_errors'])[:2000]}")
        except Unreachable as e:
            log(f"job {job['id']}: {e.message}")
            return
        except ApiError as e:
            # Without this model's files, say: let the other servers have it.
            log(f"job {job['id']}: {e.message}")
            segment.setdefault("rejectedBy", []).append(server)
            if set(segment["rejectedBy"]) >= set(self.servers()):
                return self.fail(job, e.message)
            return self.store.save(job)
        segment.update(status="running", server=server, promptId=result["prompt_id"], missing=0)
        job["status"] = "in_progress"
        self.store.save(job)
        log(f"job {job['id']} segment {index + 1}/{len(job['segments'])} on {server}")

    def cleanup(self):
        cutoff = time.time() - 3600 * float(self.config.get("keepHours", 72))
        for job in self.store.all():
            if job["status"] in ("completed", "failed") and job.get("completed_at", 0) < cutoff:
                self.store.remove(job["id"])


def legacy_job(config, job_id):
    """(server, history entry or None) of a job from before this service kept its own queue,
    whose id is a ComfyUI prompt id; None when no server knows it."""
    for server in config["comfyuiUrls"] + config["overflowUrls"]:
        try:
            entry = comfy_json(server, f"/history/{urllib.parse.quote(job_id)}").get(job_id)
            if entry:
                return server, entry
            queue = comfy_json(server, "/queue")
        except ApiError:
            continue
        if any(item[1] == job_id for item in (queue.get("queue_running") or []) + (queue.get("queue_pending") or [])):
            return server, None
    return None


def get_video(config, store, job_id):
    job = store.get(job_id)
    if job is not None:
        return public(job)
    # A client may still be waiting on a job the service started before it kept its own queue.
    found = None if job_id.startswith("video_") else legacy_job(config, job_id)
    if found is None:
        raise ApiError(404, f"no video job {job_id!r}", "not_found")
    _, entry = found
    view = {"id": job_id, "object": "video", "status": "in_progress", "progress": 50}
    status = (entry or {}).get("status") or {}
    if status.get("status_str") == "error":
        message = "ComfyUI failed to run the workflow"
        for kind, data in status.get("messages") or []:
            if kind == "execution_error":
                message = f"{data.get('node_type', 'a node')}: {data.get('exception_message', '').strip()}"
        return {**view, "status": "failed", "error": {"code": "generation_failed", "message": message}}
    if status.get("completed"):
        if output_file(entry) is None:
            return {**view, "status": "failed", "error": {"code": "no_output", "message": "the workflow saved no video"}}
        return {**view, "status": "completed", "progress": 100}
    return view


def video_content(config, store, job_id):
    job = store.get(job_id)
    if job is None and not job_id.startswith("video_"):
        found = legacy_job(config, job_id)
        item = output_file(found[1]) if found and found[1] else None
        if item is not None:
            query = urllib.parse.urlencode(
                {"filename": item["filename"], "subfolder": item.get("subfolder", ""), "type": item.get("type", "output")}
            )
            body, _ = comfy_request(found[0], f"/view?{query}", timeout=300)
            return body, VIDEO_EXTENSIONS.get(os.path.splitext(item["filename"])[1].lower(), "application/octet-stream")
    if job is None or job["status"] != "completed":
        raise ApiError(404, f"video job {job_id!r} has no finished video", "not_found")
    with open(store.file(job_id, job["result"]), "rb") as f:
        body = f.read()
    return body, VIDEO_EXTENSIONS.get(os.path.splitext(job["result"])[1], "application/octet-stream")


def make_handler(config, store):
    api_key = os.environ.get("API_KEY") or ""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

        def send(self, status, body, content_type="application/json"):
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def route(self, method):
            try:
                if api_key and self.headers.get("Authorization", "") != f"Bearer {api_key}":
                    raise ApiError(401, "invalid API key", "invalid_api_key")
                path = urllib.parse.urlparse(self.path).path.rstrip("/")
                if path.startswith("/v1"):
                    path = path[3:]
                parts = [p for p in path.split("/") if p]
                if method == "GET" and parts == ["models"]:
                    data = [{"id": m, "object": "model", "owned_by": "comfyui"} for m in config["models"]]
                    return self.send(200, {"object": "list", "data": data})
                if method == "GET" and parts == ["health"]:
                    return self.send(200, {"status": "ok"})
                if method == "POST" and parts == ["videos"]:
                    fields, files = read_form(self)
                    return self.send(200, create_video(config, store, fields, files))
                if method == "GET" and len(parts) == 2 and parts[0] == "videos":
                    return self.send(200, get_video(config, store, parts[1]))
                if method == "GET" and len(parts) == 3 and parts[0] == "videos" and parts[2] == "content":
                    body, ctype = video_content(config, store, parts[1])
                    return self.send(200, body, ctype)
                raise ApiError(404, f"no route for {method} {self.path}", "not_found")
            except ApiError as e:
                self.send(e.status, {"error": {"message": e.message, "type": e.code, "code": e.code}})
            except Exception as e:  # noqa: BLE001 - report anything else as a server error
                self.send(500, {"error": {"message": str(e), "type": "server_error", "code": "server_error"}})

        def do_GET(self):
            self.route("GET")

        def do_POST(self):
            self.route("POST")

    return Handler


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: comfyui-video-api <config.json>")
    config = load_config(sys.argv[1])
    store = Store(config["stateDir"])
    scheduler = Scheduler(config, store, float(config.get("pollSeconds", 5)))
    threading.Thread(target=scheduler.run, daemon=True).start()
    server = ThreadingHTTPServer((config.get("listen", "127.0.0.1"), int(config.get("port", 8190))), make_handler(config, store))
    overflow = f", overflow {', '.join(config['overflowUrls'])}" if config["overflowUrls"] else ""
    print(f"serving {', '.join(config['models'])} on {server.server_address}, ComfyUI at {', '.join(config['comfyuiUrls'])}{overflow}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
