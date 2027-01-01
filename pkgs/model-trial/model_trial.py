"""model-trial: fetch candidate models on request, and measure them.

  model-trial fetch    take every file in ROOT/requests: check it, download it, queue it
  model-trial pending  exit 0 if a trial is queued, 1 if not
  model-trial run      run the oldest queued trial and write its results
  model-trial expire   delete the files of trials older than keep_days

A request is ROOT/requests/NAME.json, a Lemonade recipe:

  {"name": "example-q6",                 letters, digits, . _ -
   "checkpoints": {                      "main", and if it has them "draft", "mmproj":
     "main": {"repo": "someone/Example-GGUF",    a Hugging Face model repo,
              "revision": "<40 hex digits>",     the exact commit, and
              "files": ["Example-Q6_K.gguf"]}},  the files, the first to load first
   "recipe": "llamacpp",                 or "gufo"
   "args": {"--temp": "1.0"},            optional, see ARGS
   "context": 65536,                     optional
   "labels": ["mtp"],                    optional, Lemonade's
   "lora": {"repo": ..., "revision": ..., "files": ["Example-hermes-lora.gguf"]},
   "why": "what it might improve"}       optional, copied to the results

or, for a model this host already serves (the one to compare with), its recipe
as declared: {"name": "current", "model": "user.Its-Lemonade-Name"}, with a
"lora" if its recipe names none.

A trial with a LoRA (an adapter trained for the Hermes harness) measures both:
"plain" without it and "lora" with it, taking turns, so running out of time or
a change on the host hits both alike. So two requests, the current model and
the candidate, make the four results to compare.

ROOT/status/NAME.json says where a request is: rejected, downloading, queued,
running, done or failed, and why. ROOT/results/NAME/<time>/ has result.json,
Lemonade's logs and what the agent wrote. Two results compare only if their
`versions` (Lemonade, its settings, Hermes, the tasks) are the same.

A trial ended because a service it replaced came back (a deploy) is queued
once more, for the next night. Finished results are made read-only: the agent
of a later trial has a shell in the same folder tree.

The models are served by a Lemonade of the trial's own, the same build and
engines as the host's, which knows only the trial's recipe.

Only .gguf files are fetched: never pickles or a repo's own code. `run` expects to be alone: the systemd unit gives it a private network
with nothing but loopback, no secrets, and the GPU to itself.
"""

import argparse
import ctypes
import hashlib
import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")
COMMIT = re.compile(r"[0-9a-f]{40}")
FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*")
KEYS = {"name", "model", "checkpoints", "lora", "recipe", "args", "context", "labels", "why"}
CHECKPOINTS = {"main", "draft", "mmproj"}
NUMBER = re.compile(r"-?[0-9]+(\.[0-9]+)?")
WORD = re.compile(r"[A-Za-z0-9_.=,-]+")
# A tensor pattern: a regular expression, but nothing Lemonade's splitting of
# the argument string treats specially (spaces, quotes, backslashes).
PATTERN = re.compile(r"[A-Za-z0-9_.=,*+?()|\[\]^$-]+")
# Per recipe, the server flags a request may set, and what their value must look like.
ARGS = {
    "llamacpp": {
        "--temp": NUMBER,
        "--top-p": NUMBER,
        "--top-k": NUMBER,
        "--min-p": NUMBER,
        "--n-cpu-moe": NUMBER,
        "--override-tensor": PATTERN,
        "--cache-type-k": WORD,
        "--cache-type-v": WORD,
        "--spec-type": WORD,
        "--spec-draft-n-max": NUMBER,
    },
    "gufo": {"--sessions": NUMBER, "--reasoning-effort": WORD, "--speculative": WORD},
}
LORA_FLAGS = re.compile(r"(?:^|\s)--lora(?:-scaled)?[ =](\S+)")
GIB = 1024**3
PORT = 18090
MODEL_ID = "user.trial"


class Rejected(Exception):
    """The request can't be done as written."""


def log(message):
    print(message, flush=True)


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(value, indent=2) + "\n")
    tmp.replace(path)


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def adopt_orphans():
    """Become the parent of any descendant whose own parent ends, so end_descendants finds it."""
    PR_SET_CHILD_SUBREAPER = 36
    if ctypes.CDLL(None, use_errno=True).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "could not become a subreaper")


def descendants(keep):
    """Every process below this one, except `keep` and what is below it."""
    children = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            # The name, in parentheses, may hold spaces; state and parent follow it.
            state, parent = stat.read_text().rpartition(")")[2].split()[:2]
        except OSError:
            continue  # it ended meanwhile
        children.setdefault(int(parent), []).append((int(stat.parent.name), state))
    found, todo = [], [os.getpid()]
    while todo:
        for pid, state in children.get(todo.pop(), []):
            if pid != keep:
                found.append((pid, state))
                todo.append(pid)
    return found


def end_descendants(keep):
    """End what a task left running. Hermes starts a gateway in a session of
    its own that outlives the command; it would go on using the model during
    the next task."""
    deadline = time.monotonic() + 20
    while left := descendants(keep):
        if time.monotonic() > deadline:
            raise RuntimeError(f"processes of a task would not end: {[pid for pid, _ in left]}")
        for pid, state in left:
            try:
                if state != "Z":
                    os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, os.WNOHANG)
            except (ProcessLookupError, ChildProcessError):
                pass  # gone, or not adopted yet: the next look finds it
        time.sleep(0.05)


class Trials:
    def __init__(self, config):
        self.config = config
        self.root = Path(config["root"])
        self.requests = self.root / "requests"
        self.queue = self.root / "queue"
        self.models = self.root / "models"

    def status(self, name, state, **more):
        log(f"{name}: {state}" + (f" ({more['reason']})" if more.get("reason") else ""))
        write_json(self.root / "status" / f"{name}.json", {"name": name, "state": state, "at": now(), **more})

    # ---------------------------------------------------------------- requests

    def read_request(self, path):
        # Another user writes this folder: don't follow links, don't read much.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            raw = f.read(65537)
        if len(raw) > 65536:
            raise Rejected("the request is larger than 64 KiB")
        try:
            request = json.loads(raw)
        except ValueError as e:
            raise Rejected(f"not JSON: {e}") from e
        return self.check_request(request)

    def check_request(self, r):
        if not isinstance(r, dict):
            raise Rejected("not a JSON object")
        if extra := set(r) - KEYS:
            raise Rejected(f"unknown keys: {', '.join(sorted(extra))}")
        if not NAME.fullmatch(str(r.get("name", ""))):
            raise Rejected("name must be letters, digits, . _ or -")
        if ("model" in r) == ("checkpoints" in r):
            raise Rejected("give either model (one this host serves) or checkpoints")
        if "lora" in r:
            self.check_source("lora", r["lora"])
            if len(r["lora"]["files"]) != 1:
                raise Rejected("lora must be one .gguf file")
        if "model" in r:
            if extra := set(r) & {"recipe", "args", "context", "labels"}:
                raise Rejected(f"a model this host serves is tried as declared, without {', '.join(sorted(extra))}")
            return r
        if not isinstance(r["checkpoints"], dict) or "main" not in r["checkpoints"]:
            raise Rejected("checkpoints must have a main one")
        for kind, source in r["checkpoints"].items():
            if kind not in CHECKPOINTS:
                raise Rejected(f"checkpoints may be {', '.join(sorted(CHECKPOINTS))}, not {kind}")
            self.check_source(kind, source)
        allowed = ARGS.get(str(r.get("recipe")))
        if allowed is None or r["recipe"] not in self.config["engines"]:
            raise Rejected(f"recipe must be one of: {', '.join(self.config['engines'])}")
        args = r.get("args", {})
        if not isinstance(args, dict):
            raise Rejected("args must be an object")
        for flag, value in args.items():
            if flag not in allowed:
                raise Rejected(f"args may not set {flag} (allowed: {', '.join(allowed)})")
            if not allowed[flag].fullmatch(str(value)):
                raise Rejected(f"bad value for {flag}: {value!r}")
        labels = r.get("labels", [])
        if not isinstance(labels, list) or not all(isinstance(x, str) and WORD.fullmatch(x) for x in labels):
            raise Rejected("labels must be a list of words")
        context = r.get("context", 65536)
        # Hermes refuses a server with less than 64K.
        if type(context) is not int or not 65536 <= context <= 1048576:
            raise Rejected("context must be a number from 65536 to 1048576")
        return r

    @staticmethod
    def check_source(what, source):
        if not isinstance(source, dict) or set(source) != {"repo", "revision", "files"}:
            raise Rejected(f"{what} must have repo, revision and files, nothing else")
        if not REPO.fullmatch(str(source["repo"])):
            raise Rejected(f"{what}: repo must be OWNER/NAME")
        if not COMMIT.fullmatch(str(source["revision"])):
            raise Rejected(f"{what}: revision must be a full commit hash, not a branch")
        files = source["files"]
        if not isinstance(files, list) or not files or len(files) > 50:
            raise Rejected(f"{what}: files must list 1 to 50 file names")
        for f in files:
            if not isinstance(f, str) or not FILE.fullmatch(f) or not f.endswith(".gguf"):
                raise Rejected(f"{what}: not a .gguf file name: {f!r}")

    def declared(self, name):
        """The recipe this host's Lemonade has for a model, with its files' paths."""
        recipe = self.config["recipes"].get(name.removeprefix("user."))
        if recipe is None:
            raise Rejected(f"this host declares no model {name!r}")
        if recipe["recipe"] not in self.config["engines"] or not recipe.get("checkpoints"):
            raise Rejected(f"{name} is a {recipe['recipe']} recipe; trials do {', '.join(self.config['engines'])}")
        files = {}
        for kind, checkpoint in recipe["checkpoints"].items():
            repo, _, file = checkpoint.partition(":")
            if not file.endswith(".gguf"):
                raise Rejected(f"its {kind} checkpoint names no file: {checkpoint}")
            cache = Path(self.config["hf_hub"]) / f"models--{repo.replace('/', '--')}"
            first = cache / "snapshots" / (cache / "refs/main").read_text().strip() / file
            # All parts of a split model.
            pattern = re.sub(r"-00001-of-", "-*-of-", first.name)
            found = sorted(first.parent.glob(pattern)) if pattern != first.name else [first]
            if first not in found or not all(f.is_file() for f in found):
                raise Rejected(f"{first} is not on this host")
            files[kind] = [str(f) for f in found]
        options = dict(recipe.get("recipe_options") or {})
        flag = f"{recipe['recipe']}_args"
        loras = LORA_FLAGS.findall(options.get(flag) or "")
        # --lora-scaled takes PATH:SCALE; a declared scale of 0 means "loaded but off".
        loras = [re.sub(r":[0-9.]+$", "", x) for x in loras]
        if len(loras) > 1:
            raise Rejected(f"{name} has more than one LoRA; which one is on trial?")
        if options.setdefault("ctx_size", 65536) < 65536:
            raise Rejected(f"{name} has a context under 64K, which Hermes refuses")
        options[flag] = LORA_FLAGS.sub("", options.get(flag) or "").strip()
        return {"recipe": recipe["recipe"], "options": options, "labels": recipe.get("labels", []),
                "files": files, "lora": loras[0] if loras else None}

    # ------------------------------------------------------------------- fetch

    def repo_files(self, repo, revision):
        url = f"{self.config['hub']}/api/models/{repo}/revision/{revision}?blobs=true"
        with urllib.request.urlopen(url, timeout=60) as response:
            return {f["rfilename"]: f for f in json.load(response)["siblings"]}

    def download(self, name, sources):
        """Fetch {kind: source} into models/NAME/<kind>, and return {kind: [paths]}."""
        size, listings = 0, {}
        for kind, source in sources.items():
            listings[kind] = listing = self.repo_files(source["repo"], source["revision"])
            if missing := [f for f in source["files"] if f not in listing]:
                raise Rejected(f"{kind}: not in that commit: {', '.join(missing)}")
            size += sum(listing[f]["size"] for f in source["files"])
        if size > self.config["max_model_gib"] * GIB:
            raise Rejected(f"{size / GIB:.0f} GiB; this host takes at most {self.config['max_model_gib']} GiB")
        free = shutil.disk_usage(self.root).free
        if free - size < self.config["min_free_gib"] * GIB:
            raise Rejected(f"only {free / GIB:.0f} GiB free, and {self.config['min_free_gib']} GiB must stay free")
        self.status(name, "downloading", gib=round(size / GIB, 1))
        paths = {}
        for kind, source in sources.items():
            target = self.models / name / kind
            subprocess.run(
                ["hf", "download", source["repo"], *source["files"], "--revision", source["revision"],
                 "--local-dir", str(target)], check=True, stdout=subprocess.DEVNULL)
            for f in source["files"]:
                path = target / f
                if path.stat().st_size != listings[kind][f]["size"]:
                    raise Rejected(f"{f}: wrong size after the download")
                if want := (listings[kind][f].get("lfs") or {}).get("sha256"):
                    with path.open("rb") as data:
                        if hashlib.file_digest(data, "sha256").hexdigest() != want:
                            raise Rejected(f"{f}: checksum differs from Hugging Face's")
            paths[kind] = [str(target / f) for f in source["files"]]
        return paths

    def prepare(self, r):
        """What to serve: recipe, options, labels, files, and the LoRA's path or None."""
        wanted = {"lora": r["lora"]} if "lora" in r else {}
        if "model" in r:
            serve = self.declared(str(r["model"]))
            if wanted and serve["lora"]:
                raise Rejected(f"{r['model']} already has a LoRA in its recipe, which is tried; leave lora out")
            fetched = self.download(r["name"], wanted) if wanted else {}
        else:
            fetched = self.download(r["name"], {**r["checkpoints"], **wanted})
            args = " ".join(f"{flag} {value}" for flag, value in r.get("args", {}).items())
            serve = {"recipe": r["recipe"], "labels": r.get("labels", []), "lora": None,
                     "options": {"ctx_size": r.get("context", 65536), f"{r['recipe']}_args": args},
                     "files": {kind: fetched[kind] for kind in r["checkpoints"]}}
        if wanted:
            serve["lora"] = fetched["lora"][0]
        return serve

    def fetch(self):
        failed = False
        for path in sorted(self.requests.glob("*.json")):
            name = path.stem if NAME.fullmatch(path.stem) else "unnamed"
            try:
                r = self.read_request(path)
                if r["name"] != path.stem:
                    raise Rejected("the file must be called NAME.json")
                if (self.queue / f"{name}.json").exists():
                    raise Rejected("a trial of that name is already queued")
                write_json(self.queue / f"{name}.json", {**r, "serve": self.prepare(r), "queued_at": now()})
                self.status(name, "queued")
            except (Rejected, OSError, ValueError, KeyError, subprocess.CalledProcessError) as e:
                self.status(name, "rejected", reason=str(e))
                failed = failed or not isinstance(e, Rejected)
            # Also after a failure: a request left there would start this again
            # at once, forever. Asking again resumes a partial download.
            try:
                path.unlink(missing_ok=True)
            except IsADirectoryError:
                shutil.rmtree(path)
        return 1 if failed else 0

    def expire(self):
        limit = time.time() - self.config["keep_days"] * 86400
        for d in self.models.iterdir() if self.models.is_dir() else []:
            if d.stat().st_mtime < limit and not (self.queue / f"{d.name}.json").exists():
                log(f"{d.name}: deleting its files, older than {self.config['keep_days']} days")
                shutil.rmtree(d)
        return 0

    # --------------------------------------------------------------------- run

    def queued(self):
        return sorted(self.queue.glob("*.json"), key=lambda p: p.stat().st_mtime)

    def run(self):
        queued = self.queued()
        if not queued:
            log("nothing queued")
            return 0
        entry = json.loads(queued[0].read_text())
        # Out of the queue first: a trial that takes the host down must not
        # start again the next night.
        queued_at = queued[0].stat().st_mtime
        queued[0].unlink()
        name = entry["name"]
        out = self.root / "results" / name / time.strftime("%Y%m%d-%H%M%S")
        out.mkdir(parents=True)
        self.status(name, "running", results=str(out))
        result = {"request": entry, "host": self.config["host"], "versions": self.config["versions"],
                  "started": now()}
        run = Run(self.config, entry, out, result)
        try:
            run.go()
            state, reason = "done", None
        except Exception as e:  # whatever it was, the results must say so
            state, reason = "failed", f"{type(e).__name__}: {e}"
        # Not the trial's doing, so it gets one more night, at its old place in the queue.
        again = run.interrupted and not entry.get("interrupted")
        if again:
            state = "interrupted"
            path = self.queue / f"{name}.json"
            write_json(path, {**entry, "interrupted": 1})
            os.utime(path, (queued_at, queued_at))
        result.update(state=state, finished=now(), **({"reason": reason} if reason else {}))
        write_json(out / "result.json", result)
        for d in [out, *(p for p in out.rglob("*") if p.is_dir() and not p.is_symlink())]:
            d.chmod(0o550)
        self.status(name, "queued" if again else state, results=str(out),
                    **({"reason": f"{reason}; it runs once more" if again else reason} if reason else {}))
        return 0


class Run:
    def __init__(self, config, entry, out, result):
        self.config, self.entry, self.out, self.result = config, entry, out, result
        self.serve = entry["serve"]
        self.deadline = time.monotonic() + config["run_minutes"] * 60
        self.stopped = None  # why the watchdog ended it
        self.interrupted = False  # ended by a returning service, not by the trial itself
        self.server = None

    def go(self):
        adopt_orphans()
        size = sum(os.path.getsize(f) for files in self.serve["files"].values() for f in files)
        available = self.available()
        self.result["model_gib"] = round(size / GIB, 1)
        if available < size + self.config["reserve_gib"] * GIB:
            raise RuntimeError(f"{available / GIB:.0f} GiB of memory available; the model needs "
                               f"{size / GIB:.0f} and {self.config['reserve_gib']} must stay free")
        arms = ["plain", "lora"] if self.serve["lora"] else ["plain"]
        self.result["arms"] = {arm: {} for arm in arms}
        # A fresh server for every turn: nothing one arm cached reaches the other.
        for attempt in range(1, self.config["task_runs"] + 1):
            for arm in arms:
                self.turn(arm, attempt)

    def turn(self, arm, attempt):
        result = self.result["arms"][arm]
        if self.left() < 60:
            self.tasks(arm, attempt, result)  # notes them as skipped
            return
        free_before = self.available()
        with (self.out / f"lemonade-{arm}-{attempt}.log").open("wb") as server_log:
            self.server = subprocess.Popen(
                [self.config["lemond"], "--port", str(PORT), "--host", "127.0.0.1"], env=self.lemonade(arm),
                stdout=server_log, stderr=subprocess.STDOUT)
            threading.Thread(target=self.watch, args=[self.server], daemon=True).start()
            try:
                self.load(arm, result)
                if "speed" not in result:
                    result["speed"] = self.speed()
                self.tasks(arm, attempt, result)
                # What keeping it loaded costs: its file, context and engine.
                result.setdefault("memory_gib", []).append(round((free_before - self.available()) / GIB, 1))
            except Exception as e:
                if self.stopped:
                    raise RuntimeError(self.stopped) from e
                raise RuntimeError(f"{arm}: {type(e).__name__}: {e}; see {Path(server_log.name).name}") from e
            finally:
                self.server.send_signal(signal.SIGINT)
                try:
                    self.server.wait(30)
                except subprocess.TimeoutExpired:
                    self.server.kill()
                    self.server.wait()
                end_descendants(keep=None)  # an engine it left behind
        if self.stopped:
            raise RuntimeError(self.stopped)

    def lemonade(self, arm):
        """Set up a Lemonade that knows one model, and return its environment."""
        base = self.out / "lemonade" / arm
        checkpoints = {}
        for kind, files in self.serve["files"].items():
            # Lemonade finds a model's files in a Hugging Face cache.
            cache = base / "hub" / f"models--trial--{kind}"
            snapshot = cache / "snapshots" / ("0" * 40)
            snapshot.mkdir(parents=True, exist_ok=True)
            (cache / "refs").mkdir(exist_ok=True)
            (cache / "refs/main").write_text(snapshot.name)
            for f in files:
                link = snapshot / Path(f).name
                if not link.is_symlink():
                    link.symlink_to(f)
            checkpoints[kind] = f"trial/{kind}:{Path(files[0]).name}"
        options = dict(self.serve["options"])
        if arm == "lora":
            flag = f"{self.serve['recipe']}_args"
            options[flag] = f"{options.get(flag) or ''} --lora {self.serve['lora']}".strip()
        write_json(base / "config/lemonade/user_models.json", {MODEL_ID.removeprefix("user."): {
            "checkpoints": checkpoints, "recipe": self.serve["recipe"], "recipe_options": options,
            "labels": sorted({*self.serve["labels"], "chat", "custom"})}})
        settings = json.loads(Path(self.config["lemonade_settings"]).read_text())
        write_json(base / "config/lemonade/config.json",
                   {**settings, "models_dir": str(base / "hub"), "offline": True, "max_loaded_models": 1})
        return {**os.environ, "HOME": str(base), "XDG_CONFIG_HOME": str(base / "config"),
                "LEMONADE_CACHE_DIR": str(base / "cache"), "HF_HOME": str(base / "hf")}

    @staticmethod
    def available():
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
        raise RuntimeError("no MemAvailable in /proc/meminfo")

    def watch(self, server):
        """Ends the server when memory runs low, or a service this trial replaced is back."""
        while server.poll() is None:
            if self.available() < self.config["floor_gib"] * GIB:
                self.stopped = f"stopped: less than {self.config['floor_gib']} GiB of memory left"
            for unit in self.config["exclusive_units"]:
                events = Path(self.config["cgroups"]) / unit / "cgroup.events"
                if events.exists() and "populated 1" in events.read_text():
                    self.stopped = f"stopped: {unit} was started during the trial"
                    self.interrupted = True
            if self.stopped:
                server.kill()
                return
            time.sleep(1)

    def post(self, path, body, timeout):
        return urllib.request.urlopen(urllib.request.Request(
            f"http://127.0.0.1:{PORT}/v1/{path}", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"}), timeout=max(1, timeout))

    def health(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/v1/health", timeout=10) as response:
            return json.load(response)

    def left(self):
        return self.deadline - time.monotonic()

    def load(self, arm, result):
        started = time.monotonic()
        while True:
            if self.server.poll() is not None:
                raise RuntimeError("Lemonade ended while starting")
            if time.monotonic() - started > 60:
                raise RuntimeError("Lemonade did not start within a minute")
            try:
                self.health()
                break
            except OSError:
                time.sleep(0.2)
        started = time.monotonic()
        try:
            self.post("load", {"model_name": MODEL_ID}, self.left()).close()
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"it did not load: {e.read(2000).decode(errors='replace')}") from e
        result.setdefault("load_seconds", []).append(round(time.monotonic() - started, 1))
        command = self.health()["all_models_loaded"][0]["launch_command"]
        result["command"] = command
        # An engine that ignored the LoRA would make the comparison a lie.
        if ("--lora" in command and self.serve["lora"] in command) != (arm == "lora"):
            raise RuntimeError(f"the engine was started {'without' if arm == 'lora' else 'with'} the LoRA")

    def speed(self):
        """Reading and writing speed, several times each: one run says nothing about the spread.

        Timed here rather than by the engine, so different engines compare."""
        reading, writing = [], []
        for i in range(self.config["speed_runs"]):
            # Different text from the start, so no run is served from the cache.
            text = " ".join(f"Item {i}-{n}: crate {n * 7919 % 9973} holds {n * 31 % 97} parts."
                            for n in range(self.config["speed_lines"]))
            started, first, last, usage = time.monotonic(), None, None, None
            with self.post("chat/completions", {
                    "model": MODEL_ID, "max_tokens": 256, "stream": True, "stream_options": {"include_usage": True},
                    "messages": [{"role": "user", "content": f"{text}\n\nWrite a long story about these crates."}],
                    }, self.left()) as response:
                for line in response:
                    if not line.startswith(b"data: {"):
                        continue
                    chunk = json.loads(line[6:])
                    usage = chunk.get("usage") or usage
                    delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
                    if delta.get("content") or delta.get("reasoning_content"):
                        last = time.monotonic()
                        first = first or last
            if not usage or first is None or usage["completion_tokens"] < 32 or last == first:
                raise RuntimeError(f"no speed to measure: usage {usage}")
            reading.append(usage["prompt_tokens"] / (first - started))
            writing.append((usage["completion_tokens"] - 1) / (last - first))

        def summary(values):
            return {"median": round(statistics.median(values), 1), "min": round(min(values), 1),
                    "max": round(max(values), 1), "runs": len(values)}
        return {"prompt_tokens": usage["prompt_tokens"], "read_tokens_per_second": summary(reading),
                "write_tokens_per_second": summary(writing)}

    def tasks(self, arm, attempt, result):
        done = result.setdefault("tasks", {"passed": 0, "ran": 0, "errors": 0, "planned": 0, "results": []})
        for task in sorted(p for p in Path(self.config["tasks"]).iterdir() if p.is_dir()):
            if self.left() < 60:
                one = {"task": task.name, "attempt": attempt, "outcome": "skipped: out of time"}
            elif self.server.poll() is not None:
                raise RuntimeError("Lemonade ended during the tasks")
            else:
                one = self.task(task, arm, attempt)
            log(f"  {arm}: {task.name} #{attempt}: {one['outcome']}")
            done["results"].append(one)
            done["planned"] += 1
            done["ran"] += one["outcome"] in ("pass", "fail", "timeout")
            done["passed"] += one["outcome"] == "pass"
            done["errors"] += one["outcome"].startswith("error")

    @staticmethod
    def gave_up(home, answer):
        """Why Hermes ended a run because of the model, or None.

        Hermes exits 1 for these and for its own failures alike (seen with its
        1.0.3), so this reads what it wrote. A wording this doesn't know stays
        an error, which the results count."""
        log_file = home / "logs/agent.log"
        ended = re.findall(r"Turn ended: reason=(\w+)", log_file.read_text(errors="replace")) if log_file.exists() else []
        if ended and ended[-1] == "max_iterations_reached":
            return "ran out of turns"
        if "Model generated invalid tool call" in answer.read_text(errors="replace"):
            return "called tools that don't exist"
        return None

    def confined(self, command, home, work, *shown):
        """`command`, able to write only `home`, `work` and a /tmp of its own.

        Of the trials' and the tasks' folders it also sees only `shown`, and it
        can't use the GPU or signal the server. The server it talks to is on
        the loopback it shares. /proc is the unit's: the kernel allows no new
        one inside the unit's sandbox."""
        show = [arg for path in shown for arg in ("--ro-bind", str(path), str(path))]
        return ["bwrap", "--die-with-parent", "--unshare-pid", "--ro-bind", "/", "/", "--dev", "/dev",
                "--tmpfs", "/tmp", "--tmpfs", self.config["root"], "--tmpfs", self.config["tasks"],
                *show, "--bind", str(home), str(home), "--bind", str(work), str(work), "--chdir", str(work),
                "--", *command]

    def task(self, task, arm, attempt):
        """One task for a Hermes that has never run before: its own empty home and folder."""
        base = self.out / "tasks" / f"{task.name}-{arm}-{attempt}"
        home, work = base / "home", base / "work"
        home.mkdir(parents=True)
        shutil.copytree(task / "files", work, copy_function=shutil.copyfile)
        for d in [work, *(p for p in work.rglob("*") if p.is_dir())]:
            d.chmod(0o755)  # the originals are read-only in the Nix store
        # JSON is YAML.
        (home / "config.yaml").write_text(json.dumps({
            "providers": {"trial": {"base_url": f"http://127.0.0.1:{PORT}/v1", "api_key": "none"}},
            "model": {"provider": "trial", "default": MODEL_ID, "context_length": self.serve["options"]["ctx_size"]},
            "terminal": {"backend": "local", "cwd": str(work)},
            "approvals": {"mode": "off"},
        }))
        limit = min(self.config["task_minutes"] * 60, max(1, self.left()))
        started = time.monotonic()
        with (base / "answer.txt").open("wb") as answer:
            agent = subprocess.Popen(
                self.confined(["hermes", "chat", "--query-file", str(task / "prompt.md"), "-Q", "--yolo",
                               "--provider", "trial", "-m", MODEL_ID, "-t", "terminal,file", "--max-turns", "40"],
                              home, work, task / "prompt.md"),
                env={**os.environ, "HOME": str(home), "HERMES_HOME": str(home)},
                stdin=subprocess.DEVNULL, stdout=answer, stderr=subprocess.STDOUT)
            try:
                agent.wait(limit)
                timed_out = False
            except subprocess.TimeoutExpired:
                timed_out = True
            if timed_out:
                agent.kill()
                agent.wait()
            end_descendants(keep=self.server.pid)
        seconds = round(time.monotonic() - started, 1)
        if timed_out:
            return {"task": task.name, "attempt": attempt, "outcome": "timeout", "seconds": seconds}
        if agent.returncode != 0:
            if why := self.gave_up(home, base / "answer.txt"):
                return {"task": task.name, "attempt": attempt, "outcome": "fail", "seconds": seconds, "check": why}
            # Kept apart from "fail" because the harness or the engine may have
            # caused it: answer.txt and home/logs say what happened.
            return {"task": task.name, "attempt": attempt, "outcome": f"error: hermes exited {agent.returncode}",
                    "seconds": seconds}
        # Confined too: a check may run what the agent wrote.
        script, answer = task / "check.sh", base / "answer.txt"
        check = subprocess.run(
            self.confined(["bash", str(script), str(answer)], home, work, script, answer),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        return {"task": task.name, "attempt": attempt, "outcome": "pass" if check.returncode == 0 else "fail",
                "seconds": seconds, **({"check": check.stdout[-500:]} if check.returncode else {})}


def main():
    parser = argparse.ArgumentParser(description="Fetch and measure candidate models")
    parser.add_argument("--config", required=True)
    parser.add_argument("command", choices=["fetch", "pending", "run", "expire"])
    args = parser.parse_args()
    trials = Trials(json.loads(Path(args.config).read_text()))
    if args.command == "pending":
        return 0 if trials.queued() else 1
    return getattr(trials, args.command)()


if __name__ == "__main__":
    sys.exit(main())
