"""Running politely on shared machines, and the content check.

Gate: called before every request to the model (screenplay.BEFORE_REQUEST).
  * min_free_gib: if this machine's available memory is below it, the run stops with exit
    code 75 (EX_TEMPFAIL); work done so far is kept, and the next run resumes from it.
  * share "free-slot": wait until the server (Lemonade's /health) has this model loaded or a
    free slot for one more chat model, so the run never makes it evict another model.
    "always": don't check.
  * renders: a ComfyUI server's URL, for one that shares the model server's GPU: wait while
    it renders, since both slow to a crawl together. One that doesn't answer isn't waited for.

Content check: after the story summary, the model is asked the config's [check] prompt
about it. "yes" or "unclear" flags the book for review. Without a prompt the check refuses
to run rather than pass.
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
                 meminfo="/proc/meminfo", sleep=time.sleep, log=None, renders=None):
        self.url, self.model, self.key, self.share = url.rstrip("/"), model, key, share
        self.min_free_gib, self.poll, self.meminfo, self.sleep = min_free_gib, poll, meminfo, sleep
        self.log = log or (lambda msg: print(msg, file=sys.stderr, flush=True))
        self.renders = renders.rstrip("/") if renders else None
        self.waiting = None

    def rendering(self):
        """Whether the ComfyUI at self.renders is rendering now."""
        try:
            with urllib.request.urlopen(self.renders + "/queue", timeout=30) as r:
                return bool(json.load(r).get("queue_running"))
        except (OSError, ValueError, AttributeError):
            return False

    def health(self):
        req = urllib.request.Request(self.url + "/health", headers={"Authorization": f"Bearer {self.key}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    def blocked(self):
        """Why not to send a request now, or None."""
        if self.renders and self.rendering():
            return f"{self.renders} is rendering"
        if self.share != "free-slot":
            return None
        try:
            names, limit = loaded_models(self.health())
        except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError):
            return None  # let the request itself fail and be retried
        # /health drops the "user." that a registered model has in /models and in requests.
        ours = self.model.removeprefix("user.") in {n.removeprefix("user.") for n in names}
        if ours or limit is None or len(names) < limit:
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
            reason = self.blocked()
            if not reason:
                if self.waiting:
                    self.log("resuming: the server has room again")
                self.waiting = None
                return
            if reason != self.waiting:
                self.log(f"waiting: {reason}")
            self.waiting = reason
            self.sleep(self.poll)


# The question itself (what to look for, what counts and what doesn't) comes from the
# config's [check] prompt; this wraps it with the summary and the answer format.
CHECK_PROMPT = """Below is a machine-made summary of a manga. {question}

Synopsis: {synopsis}

Cast: {cast}

Scenes:
{scenes}

Reply with this JSON only:
{{"verdict": "no" or "yes" or "unclear", "reason": "<one sentence; for yes or unclear, what in the summary suggests it>", "pages": "<pages concerned, or empty>"}}"""


def _page_text(page):
    """What one page shows and says, on one line."""
    parts = []
    for pan in page.get("panels") or []:
        parts += [str(pan.get("setting") or ""), str(pan.get("description") or "")]
        parts += [f'"{d.get("text")}"' for d in pan.get("dialogue") or [] if d.get("text")]
    return " ".join(p for p in parts if p) or "(nothing described)"


def content_check(summary, cast_line, call, question, pages=()):
    """{"verdict": "no"|"yes"|"unclear", "reason", "pages", "flagged": bool}.
    question: the check's instructions (the config's [check] prompt); required.
    pages: the screenplay's pages, judged instead of the scenes when the book tells no story
    (a volume's cover and front matter)."""
    if not (question or "").strip():
        raise ValueError("the content check has no question: set [check] prompt in the config")
    index = summary.get("index") or {}
    scenes = "\n".join(f"[pages {s.get('pages')}] {s.get('summary', '')}" for s in index.get("scenes") or [])
    if not scenes:
        scenes = "\n".join(f"[page {p.get('page')}] {_page_text(p)}" for p in pages)
    answer = call(CHECK_PROMPT.format(question=question.strip(), synopsis=index.get("synopsis") or "(none)",
                                      cast=cast_line or "unknown", scenes=scenes or "(none)"), "content check")
    verdict = str(answer.get("verdict") or "unclear").strip().lower()
    if verdict not in ("no", "yes", "unclear"):
        verdict = "unclear"
    return {"verdict": verdict, "reason": str(answer.get("reason") or ""), "pages": str(answer.get("pages") or ""),
            "flagged": verdict != "no"}
