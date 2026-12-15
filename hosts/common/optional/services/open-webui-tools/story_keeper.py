"""
title: Story Keeper
description: Keeps a long story consistent. The chat's first message is the brief; the keeper turns it into a story bible (an outline, the characters, standing facts and open threads) kept in an ordinary note you can read and edit. Before every chapter the writer is given the bible and the next plot points, and only the latest chapters of the chat; after every chapter the keeper records what changed.
version: 0.1.0
"""

import asyncio
import json
import os
import re
import time

from pydantic import BaseModel, Field

# Updates still running, by chat id, so the next turn can wait for its bible.
PENDING: dict[str, asyncio.Task] = {}

PLAN_PROMPT = """You are the continuity editor for a long story. Below is the author's brief. Build the story bible a writer will follow chapter by chapter.

BRIEF:
{brief}

Reply with JSON only:
{{"title": "a short working title",
 "outline": ["each plot point the brief describes or clearly implies, in order, one short line each; don't invent an ending the brief doesn't give"],
 "facts": {{"Subject (a character's name, a place or an object)": ["one standing fact per line: age, looks, role, relationships, history, rules"]}},
 "open_threads": ["set-ups the brief means to pay off later"]}}"""

UPDATE_PROMPT = """You are the continuity editor for a long story. Below is the story bible and the newest chapter. Record only what the chapter adds or changes. Read carefully: take names, ages and history from what the text actually says, and don't guess.

STORY BIBLE:
{bible}

THE READER ASKED FOR:
{request}

NEWEST CHAPTER:
{chapter}

Reply with JSON only:
{{"summary": "one line: what happened in this chapter",
 "outline_done": ["exact text of each outline item this chapter carried out"],
 "facts": [{{"subject": "character, place or object", "fact": "a standing fact later chapters must not contradict", "replaces": "exact text of an earlier fact it corrects, or empty"}}],
 "threads_opened": ["a set-up the story clearly means to pay off later; skip small details"],
 "threads_closed": ["exact text of an open thread this chapter resolved"]}}
Keep facts to what matters later: who people are, how they look, their relationships, who knows what, standing rules and schedules, where key objects are."""

GUIDE = """STORY BIBLE (from the note "{title}"; the author may have edited it, and it is canon):

{bible}

{next}Write the next chapter as the reader asks in their message. Keep every fact in the bible; don't contradict it. Stay in scene and don't rush ahead of the plot points."""


class Filter:
    class Valves(BaseModel):
        priority: int = Field(default=0, description="Order among the model's filters (lower runs first).")
        keeper_model: str = Field(
            default="",
            description="Model that keeps the bible (an Open WebUI model id). Empty: the chat's own model.",
        )
        keep_recent_turns: int = Field(
            default=3,
            description="Exchanges (request and chapter) the writer still sees besides the brief; older ones are covered by the bible.",
        )
        next_plot_points: int = Field(default=3, description="Unfinished outline items shown to the writer each turn.")
        wait_seconds: int = Field(
            default=300,
            description="How long a new turn waits for the previous chapter's bible update before writing without it.",
        )
        max_tokens: int = Field(default=16000, description="Token limit for the keeper's replies.")

    def __init__(self):
        self.valves = self.Valves()

    # ---- state: which note belongs to which chat -------------------------

    def _state_path(self, chat_id):
        root = os.path.join(os.environ.get("DATA_DIR", "."), "story_keeper")
        os.makedirs(root, exist_ok=True)
        return os.path.join(root, re.sub(r"[^A-Za-z0-9_-]", "_", chat_id) + ".json")

    def _load(self, chat_id):
        try:
            with open(self._state_path(chat_id), encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return None

    def _save(self, chat_id, state):
        path = self._state_path(chat_id)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(state, f, indent=1)
        os.replace(path + ".tmp", path)

    # ---- the bible note, as markdown -------------------------------------

    @staticmethod
    def _parse(md):
        bible = {"outline": [], "facts": {}, "open_threads": [], "chapters": [], "preamble": ""}
        section, subject = None, None
        pre = []
        for line in md.splitlines():
            if line.startswith("## "):
                section = line[3:].strip().lower()
                subject = None
                continue
            if section is None:
                pre.append(line)
                continue
            if section.startswith("fact") and line.startswith("### "):
                subject = line[4:].strip()
                bible["facts"].setdefault(subject, [])
                continue
            m = re.match(r"\s*[-*]\s+(\[( |x|X)\]\s+)?(.*\S)", line)
            if not m:
                continue
            text = m.group(3)
            if section.startswith("outline"):
                bible["outline"].append({"text": text, "done": (m.group(2) or " ").lower() == "x"})
            elif section.startswith("fact"):
                bible["facts"].setdefault(subject or "General", []).append(text)
            elif section.startswith("open"):
                bible["open_threads"].append(text)
            elif section.startswith("chapter"):
                bible["chapters"].append(re.sub(r"^\d+\.\s*", "", text))
        bible["preamble"] = "\n".join(pre).strip()
        return bible

    @staticmethod
    def _render(bible, title):
        out = [bible.get("preamble") or (
            f"# {title}\n\n_Story bible kept by Story Keeper for one chat. Edit freely: the writer reads it "
            "before every chapter. Keep the section headings; unticked Outline items are the plot points still "
            "to come, and you can add, reword or reorder them._"
        ), "", "## Outline"]
        out += [f"- [{'x' if o['done'] else ' '}] {o['text']}" for o in bible["outline"]]
        out += ["", "## Facts"]
        for subject, facts in bible["facts"].items():
            out += ["", f"### {subject}"] + [f"- {f}" for f in facts]
        out += ["", "## Open threads"] + [f"- {t}" for t in bible["open_threads"]]
        out += ["", "## Chapters so far"] + [f"- {i}. {s}" for i, s in enumerate(bible["chapters"], 1)]
        return "\n".join(out) + "\n"

    @staticmethod
    def _for_writer(bible):
        lines = []
        for subject, facts in bible["facts"].items():
            lines.append(f"{subject}:")
            lines += [f"- {f}" for f in facts]
        if bible["open_threads"]:
            lines.append("Open threads:")
            lines += [f"- {t}" for t in bible["open_threads"]]
        if bible["chapters"]:
            lines.append("The story so far, chapter by chapter:")
            lines += [f"{i}. {s}" for i, s in enumerate(bible["chapters"], 1)]
        return "\n".join(lines) or "(nothing recorded yet)"

    async def _read_note(self, note_id, request, user):
        from open_webui.tools.builtin import view_note

        got = json.loads(await view_note(note_id, __request__=request, __user__=user))
        return got.get("content") if "error" not in got else None

    async def _write_note(self, note_id, md, request, user):
        from open_webui.tools.builtin import replace_note_content

        return json.loads(await replace_note_content(note_id, content=md, __request__=request, __user__=user))

    # ---- the keeper model ------------------------------------------------

    async def _ask(self, prompt, model_id, request, user):
        from open_webui.models.users import Users
        from open_webui.utils.chat import generate_chat_completion

        form = {
            "model": self.valves.keeper_model or model_id,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "max_tokens": self.valves.max_tokens,
            "temperature": 0.2,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        for _ in range(3):
            try:
                resp = await generate_chat_completion(
                    request, form, await Users.get_user_by_id(user["id"]), bypass_filter=True
                )
                if hasattr(resp, "body"):
                    resp = json.loads(resp.body)
                text = resp["choices"][0]["message"].get("content") or ""
                s, e = text.find("{"), text.rfind("}")
                return json.loads(text[s : e + 1])
            except Exception as ex:
                last = ex
        raise RuntimeError(f"the keeper model gave no usable answer: {last}")

    # ---- hooks -----------------------------------------------------------

    @staticmethod
    async def _status(emit, text, done=True):
        if emit:
            await emit({"type": "status", "data": {"description": text, "done": done}})

    @staticmethod
    def _text(content):
        if isinstance(content, list):
            return "\n".join(p.get("text", "") for p in content if isinstance(p, dict))
        return content or ""

    async def inlet(self, body, __user__=None, __request__=None, __metadata__=None, __model__=None,
                    __event_emitter__=None):
        chat_id = (__metadata__ or {}).get("chat_id")
        messages = body.get("messages") or []
        if not chat_id or chat_id.startswith("local:") or not messages:
            return body
        model_id = (__model__ or {}).get("id") or body.get("model")
        state = self._load(chat_id)
        users = [m for m in messages if m.get("role") == "user"]

        if state is None:
            if len(users) != 1:
                return body  # a chat that began before the keeper was attached
            await self._status(__event_emitter__, "Setting up the story bible…", done=False)
            try:
                plan = await self._ask(PLAN_PROMPT.format(brief=self._text(users[0]["content"])), model_id,
                                       __request__, __user__)
            except Exception as ex:
                await self._status(__event_emitter__, f"Story Keeper: could not set up the bible ({ex})")
                return body
            from open_webui.tools.builtin import write_note

            title = f"Story bible: {plan.get('title') or 'untitled'}"
            bible = {"outline": [{"text": t, "done": False} for t in plan.get("outline", [])],
                     "facts": {k: list(v) for k, v in (plan.get("facts") or {}).items()},
                     "open_threads": list(plan.get("open_threads", [])), "chapters": [], "preamble": ""}
            made = json.loads(await write_note(title, self._render(bible, title), __request__=__request__,
                                               __user__=__user__))
            if "id" not in made:
                await self._status(__event_emitter__, f"Story Keeper: could not save the bible ({made})")
                return body
            state = {"note_id": made["id"], "title": title, "done": [], "created": int(time.time())}
            self._save(chat_id, state)
            await self._status(__event_emitter__, f"Story bible saved as the note “{title}”")

        pending = PENDING.get(chat_id)
        if pending and not pending.done():
            await self._status(__event_emitter__, "Waiting for the story bible to catch up…", done=False)
            try:
                await asyncio.wait_for(asyncio.shield(pending), timeout=self.valves.wait_seconds)
            except Exception:
                pass

        md = await self._read_note(state["note_id"], __request__, __user__)
        if md is None:
            await self._status(__event_emitter__, "Story Keeper: the bible note is gone; writing without it")
            return body
        bible = self._parse(md)
        todo = [o["text"] for o in bible["outline"] if not o["done"]][: self.valves.next_plot_points]
        nxt = ("NEXT PLOT POINTS, in order (work toward them; one chapter needn't cover them all):\n"
               + "\n".join(f"- {t}" for t in todo) + "\n\n") if todo else (
            "The outline is used up: carry on in the direction the story points.\n\n")
        guide = GUIDE.format(title=state["title"], bible=self._for_writer(bible), next=nxt)

        system = [m for m in messages if m.get("role") == "system"]
        rest = [m for m in messages if m.get("role") != "system"]
        keep = self.valves.keep_recent_turns * 2 + 1
        if len(rest) > keep + 1:
            rest = rest[:1] + rest[-keep:]  # the brief, then the latest exchanges
        if system:
            system[0] = {**system[0], "content": self._text(system[0].get("content")) + "\n\n" + guide}
        else:
            system = [{"role": "system", "content": guide}]
        body["messages"] = system + rest
        await self._status(__event_emitter__, f"Following “{state['title']}”" + (f": next, {todo[0]}" if todo else ""))
        return body

    async def outlet(self, body, __user__=None, __request__=None, __metadata__=None, __model__=None,
                     __event_emitter__=None):
        chat_id = body.get("chat_id") or (__metadata__ or {}).get("chat_id")
        state = self._load(chat_id) if chat_id else None
        messages = body.get("messages") or []
        if not state or len(messages) < 2 or messages[-1].get("role") != "assistant":
            return body
        reply = messages[-1]
        if reply.get("id") in state["done"]:
            return body
        chapter = self._text(reply.get("content"))
        request = next((self._text(m.get("content")) for m in reversed(messages[:-1]) if m.get("role") == "user"), "")
        model_id = (__model__ or {}).get("id") or body.get("model")
        task = asyncio.create_task(self._update(chat_id, state, reply.get("id"), chapter, request, model_id,
                                                __request__, __user__, __event_emitter__))
        PENDING[chat_id] = task
        return body

    async def _update(self, chat_id, state, reply_id, chapter, request, model_id, req, user, emit):
        try:
            await self._status(emit, "Updating the story bible…", done=False)
            md = await self._read_note(state["note_id"], req, user)
            if md is None:
                return
            delta = await self._ask(UPDATE_PROMPT.format(bible=md, request=request, chapter=chapter), model_id,
                                    req, user)
            # Apply to the note as it is now, so edits made meanwhile survive.
            md = await self._read_note(state["note_id"], req, user)
            if md is None:
                return
            bible = self._parse(md)
            done = set(delta.get("outline_done") or [])
            for o in bible["outline"]:
                if o["text"] in done:
                    o["done"] = True
            for f in delta.get("facts") or []:
                subject, fact, old = f.get("subject") or "General", f.get("fact") or "", f.get("replaces") or ""
                bucket = bible["facts"].setdefault(subject, [])
                if old and old in bucket:
                    bucket[bucket.index(old)] = fact
                elif fact and fact not in bucket:
                    bucket.append(fact)
            closed = set(delta.get("threads_closed") or [])
            bible["open_threads"] = [t for t in bible["open_threads"] if t not in closed]
            bible["open_threads"] += [t for t in delta.get("threads_opened") or [] if t not in bible["open_threads"]]
            if delta.get("summary"):
                bible["chapters"].append(delta["summary"])
            await self._write_note(state["note_id"], self._render(bible, state["title"]), req, user)
            state["done"].append(reply_id)
            self._save(chat_id, state)
            await self._status(emit, f"Story bible updated: {len(done)} plot point(s) done, "
                                     f"{len(bible['open_threads'])} open thread(s)")
        except Exception as ex:
            await self._status(emit, f"Story Keeper: the bible was not updated ({ex})")
        finally:
            PENDING.pop(chat_id, None)
