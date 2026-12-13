"""OpenAI-style video generation API in front of a ComfyUI server.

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

A job's id is its ComfyUI prompt id, so jobs survive a restart of this
service for as long as ComfyUI keeps their history. Standard library only.

Usage: comfyui-video-api <config.json>
"""

import email.parser
import email.policy
import json
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VIDEO_EXTENSIONS = {".mp4": "video/mp4", ".webm": "video/webm", ".mkv": "video/x-matroska", ".mov": "video/quicktime"}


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
    config["comfyuiUrl"] = config["comfyuiUrl"].rstrip("/")
    return config


# --- ComfyUI client ----------------------------------------------------------


def comfy_request(config, path, data=None, headers=None, timeout=60):
    req = urllib.request.Request(config["comfyuiUrl"] + path, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(), r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:2000]
        raise ApiError(502, f"ComfyUI returned {e.code} for {path}: {detail}", "upstream_error")
    except (urllib.error.URLError, OSError) as e:
        raise ApiError(502, f"Cannot reach ComfyUI at {config['comfyuiUrl']}: {e}", "upstream_error")


def comfy_json(config, path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    headers = {} if payload is None else {"Content-Type": "application/json"}
    body, _ = comfy_request(config, path, data, headers)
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


def upload_image(config, content, content_type):
    ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}.get(content_type, ".png")
    body, ctype = multipart(
        {"type": "input", "overwrite": "true"},
        [("image", f"video-api-{uuid.uuid4().hex}{ext}", content, content_type or "image/png")],
    )
    result, _ = comfy_request(config, "/upload/image", body, {"Content-Type": ctype})
    result = json.loads(result)
    name = result["name"]
    return f"{result['subfolder']}/{name}" if result.get("subfolder") else name


# --- request handling --------------------------------------------------------


def parse_size(value, model):
    multiple = int(model.get("sizeMultiple", 32))
    max_side = int(model.get("maxSide", 1280))
    try:
        w, h = (int(v) for v in str(value).lower().split("x"))
    except ValueError:
        raise ApiError(400, f"size must be WIDTHxHEIGHT, got {value!r}")

    def fit(v):
        return max(multiple, min(max_side, round(v / multiple) * multiple))

    return fit(w), fit(h)


def frames_for(seconds, model):
    fps = int(model.get("fps", 24))
    seconds, longest = float(seconds), float(model.get("maxSeconds", 5))
    if seconds > longest:
        # Refused, not shortened: clients such as Open WebUI don't pass the
        # job's real length on, so a chat model would report what it asked for.
        raise ApiError(400, f"this model makes videos of at most {longest:g} seconds; ask for {longest:g} or fewer")
    step = int(model.get("frameMultiple", 4))
    # Video models want step*k + 1 frames (the first frame plus whole chunks).
    return max(1, round(seconds * fps / step)) * step + 1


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


class Jobs:
    """Requests this process started, for the details ComfyUI does not keep."""

    def __init__(self):
        self.lock = threading.Lock()
        self.jobs = {}

    def add(self, job):
        with self.lock:
            self.jobs[job["id"]] = job
            # Keep the most recent few hundred.
            for old in list(self.jobs)[:-500]:
                del self.jobs[old]

    def get(self, job_id):
        with self.lock:
            return dict(self.jobs.get(job_id) or {})


def create_video(config, jobs, fields, files):
    models = config["models"]
    model_id = fields.get("model") or config.get("defaultModel") or next(iter(models))
    model = models.get(model_id)
    if model is None:
        raise ApiError(404, f"unknown model {model_id!r}; available: {', '.join(models)}", "model_not_found")
    prompt = (fields.get("prompt") or "").strip()
    if not prompt:
        raise ApiError(400, "prompt is required")

    seconds = fields.get("seconds") or fields.get("duration") or model.get("defaultSeconds", 5)
    try:
        frames = frames_for(seconds, model)
    except ValueError:
        raise ApiError(400, f"seconds must be a number, got {seconds!r}")
    width, height = parse_size(fields.get("size") or model.get("defaultSize", "832x480"), model)

    image = files.get("input_reference")
    workflow = model["workflow"]
    image_name = None
    if image:
        if model["imageWorkflow"] is None:
            raise ApiError(400, f"model {model_id!r} does not take a start image")
        workflow = model["imageWorkflow"]
        image_name = upload_image(config, image[0], image[1])
    elif workflow is None:
        raise ApiError(400, f"model {model_id!r} only makes videos from a start image; send one as input_reference")

    values = {
        # The model's own fixed placeholders (model files, sampler settings).
        **model.get("substitutions", {}),
        "%PROMPT%": prompt,
        "%SEED%": random.randint(0, 2**53),
        "%WIDTH%": width,
        "%HEIGHT%": height,
        "%FRAMES%": frames,
        "%FPS%": int(model.get("fps", 24)),
        "%PREFIX%": config.get("outputPrefix", "video/api") + "-" + model_id,
    }
    if image_name:
        values["%IMAGE%"] = image_name

    result = comfy_json(config, "/prompt", {"prompt": fill(workflow, values), "client_id": "comfyui-video-api"})
    if result.get("node_errors"):
        raise ApiError(400, f"ComfyUI rejected the workflow: {json.dumps(result['node_errors'])[:2000]}")
    job = {
        "id": result["prompt_id"],
        "object": "video",
        "model": model_id,
        "status": "queued",
        "progress": 0,
        "created_at": int(time.time()),
        "seconds": str(round((frames - 1) / int(model.get("fps", 24)))),
        "size": f"{width}x{height}",
    }
    jobs.add(job)
    return job


def output_file(entry):
    """The first video file a finished ComfyUI prompt wrote."""
    for node in (entry.get("outputs") or {}).values():
        for key in ("videos", "gifs", "images"):
            for item in node.get(key) or []:
                ext = os.path.splitext(item.get("filename", ""))[1].lower()
                if ext in VIDEO_EXTENSIONS:
                    return item
    return None


def get_video(config, jobs, job_id):
    job = jobs.get(job_id) or {"id": job_id, "object": "video", "created_at": int(time.time())}
    history = comfy_json(config, f"/history/{urllib.parse.quote(job_id)}")
    entry = history.get(job_id)
    if entry:
        status = entry.get("status") or {}
        if status.get("status_str") == "error":
            message = "ComfyUI failed to run the workflow"
            for kind, data in status.get("messages") or []:
                if kind == "execution_error":
                    message = f"{data.get('node_type', 'a node')}: {data.get('exception_message', '').strip()}"
            return {**job, "status": "failed", "error": {"code": "generation_failed", "message": message}}
        if status.get("completed"):
            if output_file(entry) is None:
                return {**job, "status": "failed", "error": {"code": "no_output", "message": "the workflow saved no video"}}
            return {**job, "status": "completed", "progress": 100, "completed_at": int(time.time())}
    queue = comfy_json(config, "/queue")
    if any(item[1] == job_id for item in queue.get("queue_running") or []):
        return {**job, "status": "in_progress", "progress": 50}
    if any(item[1] == job_id for item in queue.get("queue_pending") or []):
        return {**job, "status": "queued", "progress": 0}
    if entry:
        return {**job, "status": "in_progress", "progress": 90}
    raise ApiError(404, f"no video job {job_id!r}", "not_found")


def video_content(config, job_id):
    history = comfy_json(config, f"/history/{urllib.parse.quote(job_id)}")
    entry = history.get(job_id)
    item = output_file(entry) if entry else None
    if item is None:
        raise ApiError(404, f"video job {job_id!r} has no finished video", "not_found")
    query = urllib.parse.urlencode(
        {"filename": item["filename"], "subfolder": item.get("subfolder", ""), "type": item.get("type", "output")}
    )
    body, _ = comfy_request(config, f"/view?{query}", timeout=300)
    ext = os.path.splitext(item["filename"])[1].lower()
    return body, VIDEO_EXTENSIONS.get(ext, "application/octet-stream")


def make_handler(config, jobs):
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
                    return self.send(200, create_video(config, jobs, fields, files))
                if method == "GET" and len(parts) == 2 and parts[0] == "videos":
                    return self.send(200, get_video(config, jobs, parts[1]))
                if method == "GET" and len(parts) == 3 and parts[0] == "videos" and parts[2] == "content":
                    body, ctype = video_content(config, parts[1])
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
    server = ThreadingHTTPServer((config.get("listen", "127.0.0.1"), int(config.get("port", 8190))), make_handler(config, Jobs()))
    print(f"serving {', '.join(config['models'])} on {server.server_address}, ComfyUI at {config['comfyuiUrl']}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
