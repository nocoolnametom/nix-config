"""Running politely on shared machines, and the content check.

Gate: called before every request to the model (screenplay.BEFORE_REQUEST).
  * min_free_gib: if this machine's available memory is below it, the run stops with exit
    code 75 (EX_TEMPFAIL); work done so far is kept, and the next run resumes from it.
  * share "free-slot": wait until the server (Lemonade's /health) has this model loaded or a
    free slot for one more chat model, so the run never makes it evict another model.
    "always": don't check.

Content check: after the story summary, the model is asked whether any sexual content
involves a character who is, or is presented as, under 18. "yes" or "unclear" flags the
book: the CLI then writes nothing about it (no ComicInfo, tags, Markdown or JSON) and exits
with code 3, for a person to review.
"""
import json
import sys
import time
import urllib.error
import urllib.request

EXIT_LOW_MEMORY = 75
EXIT_FLAGGED = 3


def mem_available_gib(path="/proc/meminfo"):
    with open(path) as f:
        for line in f:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024 / 1024
    return float("inf")


def loaded_models(health):
    """(names of loaded chat models, how many may be loaded) from a /health answer."""
    names = []
    for m in health.get("all_models_loaded") or []:
        if isinstance(m, str):
            names.append(m)
        elif isinstance(m, dict) and m.get("type", "llm") == "llm":
            name = m.get("model_name") or m.get("name") or m.get("id")
            if name:
                names.append(name)
    limit = (health.get("max_models") or {}).get("llm")
    return names, limit if isinstance(limit, int) else None


class Gate:
    def __init__(self, url, model, key="", share="always", min_free_gib=0.0, poll=60,
                 meminfo="/proc/meminfo", sleep=time.sleep, log=None):
        self.url, self.model, self.key, self.share = url.rstrip("/"), model, key, share
        self.min_free_gib, self.poll, self.meminfo, self.sleep = min_free_gib, poll, meminfo, sleep
        self.log = log or (lambda msg: print(msg, file=sys.stderr, flush=True))
        self.waiting = None

    def health(self):
        req = urllib.request.Request(self.url + "/health", headers={"Authorization": f"Bearer {self.key}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    def blocked(self):
        """Why not to send a request now, or None."""
        try:
            names, limit = loaded_models(self.health())
        except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError):
            return None  # let the request itself fail and be retried
        if self.model in names or limit is None or len(names) < limit:
            return None
        return f"the server has {', '.join(names)} loaded and no free slot"

    def check_memory(self):
        if self.min_free_gib:
            free = mem_available_gib(self.meminfo)
            if free < self.min_free_gib:
                self.log(f"stopping: {free:.1f} GiB of memory available, below {self.min_free_gib} GiB "
                         "(work so far is kept; a later run resumes)")
                raise SystemExit(EXIT_LOW_MEMORY)

    def __call__(self):
        while True:
            self.check_memory()
            reason = self.blocked() if self.share == "free-slot" else None
            if not reason:
                if self.waiting:
                    self.log("resuming: the server has room again")
                self.waiting = None
                return
            if reason != self.waiting:
                self.log(f"waiting: {reason}")
            self.waiting = reason
            self.sleep(self.poll)


CHECK_PROMPT = """Below is a machine-made summary of a manga. Check it for one thing only: whether any sexual content in it involves a character who is, or is presented as, under 18.

Count as under 18: a stated age under 18; a character called a child or kid; an elementary, middle or high school student (by school year, not by costume); a childlike body that the sexual content stresses.
Not under 18 by itself: adults in school uniforms or costumes, university students, characters stated to be 18 or older, small or youthful-looking adults with no sign of a younger age.
If the summary shows no sexual content at all, the answer is "no".

Synopsis: {synopsis}

Cast: {cast}

Scenes:
{scenes}

Reply with this JSON only:
{{"minor": "no" or "yes" or "unclear", "reason": "<one sentence; for yes or unclear, what in the summary suggests it>", "pages": "<pages concerned, or empty>"}}"""


def content_check(summary, cast_line, call):
    """{"minor": "no"|"yes"|"unclear", "reason", "pages", "flagged": bool}."""
    index = summary.get("index") or {}
    scenes = "\n".join(f"[pages {s.get('pages')}] {s.get('summary', '')}" for s in index.get("scenes") or [])
    answer = call(CHECK_PROMPT.format(synopsis=index.get("synopsis") or "(none)", cast=cast_line or "unknown",
                                      scenes=scenes or "(none)"), "content check")
    minor = str(answer.get("minor") or "unclear").strip().lower()
    if minor not in ("no", "yes", "unclear"):
        minor = "unclear"
    return {"minor": minor, "reason": str(answer.get("reason") or ""), "pages": str(answer.get("pages") or ""),
            "flagged": minor != "no"}
