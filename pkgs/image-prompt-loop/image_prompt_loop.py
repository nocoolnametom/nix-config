"""image-prompt-loop: local, self-correcting image generation.

Two commands:

  describe IMAGE
      Ask a captioning model (JoyCaption by default) to write a prompt that
      would reproduce IMAGE.

  refine (--prompt TEXT | --reference IMAGE) --backend comfyui|invokeai ...
      Render the prompt on ComfyUI or InvokeAI, show the result to a vision
      model, let it list what doesn't match and rewrite the prompt, then render
      again. Stops at --target-score or after --rounds, and keeps every round's
      image plus a JSON log in --out.

  refine --reference IMAGE --restyle STYLE ...
      Keep IMAGE's content (subjects, clothing, pose, setting, composition)
      but render it in another style, e.g. an illustration as a photograph.

Only the Python standard library is used. All servers are reached over HTTP:
Ollama for the language/vision models, and ComfyUI or InvokeAI for rendering.
"""

import argparse
import base64
import json
import os
import random
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ENV_PREFIX = "IMAGE_PROMPT_LOOP_"

# Prompt templates from JoyCaption Beta One's caption types. JoyCaption was
# trained on these phrasings, so they work better than free-form requests.
CAPTION_STYLES = {
    "sd": "Output a stable diffusion prompt that is indistinguishable from a real stable diffusion prompt.",
    "booru": "Write a list of Booru-like tags for this image.",
    "descriptive": "Write a detailed description for this image.",
    "straightforward": (
        "Write a straightforward caption for this image. Begin with the main subject and medium. "
        "Mention pivotal elements. Omit mood and speculative wording."
    ),
}

CRITIC_SYSTEM_PROMPT = """You are a strict art director reviewing images made by a text-to-image model.
You compare the generated image against the goal and report concrete, visible problems.

Check, in this order:
1. Subjects: are all requested subjects present, and is the count right?
2. Attributes: clothing, colors, materials, expressions, poses, held objects.
3. Setting and composition: background, framing, camera angle, lighting.
4. Style and medium: photo vs illustration, art style, color palette.
5. Defects: count the legs, arms, hands and fingers you can actually see. Look for
   extra or fused limbs, impossible anatomy or posture, malformed faces, and ANY text,
   watermark, signature or logo (these are always problems unless the goal asks for them).

Only report problems you can point to in the image, judged against the goal. Don't
"correct" details the goal didn't specify using your own beliefs about how things look.
Something listed under problems must not also be listed under matches.

Scoring: 10 means every requirement is met with no defects. Take off points for each
problem. Never give 9 or 10 if any problem is listed.

When rewriting the prompt:
- Keep the original goal's intent. Never drop a requirement from the goal.
- Keep the same prompt format as the current prompt (comma-separated tags stay tags,
  prose stays prose).
- Fix the listed problems specifically: strengthen or reorder the words for missing
  elements, and describe what should be there.
- Never write negations ("no X", "without X") in revised_prompt. Image models read the
  word X and draw it. Put unwanted things (watermark, text, extra fingers, blur...) in
  negative_additions as short tags instead, and say what should be there in the prompt.
- Don't pad with generic quality words ("masterpiece", "best quality", "8k") unless the
  current prompt already uses them.
- Keep revised_prompt close to the current prompt's length: change what the problems
  require and leave the rest alone. Never repeat a phrase.
"""

# The length limits are enforced while the model generates (Ollama turns the
# schema into a grammar). Without them qwen3-vl sometimes repeats tags inside
# revised_prompt until the whole context is used up.
CRITIC_SCHEMA = {
    "type": "object",
    "properties": {
        # Listed before the score so the model reasons about problems first
        "problems": {"type": "array", "maxItems": 8, "items": {"type": "string", "maxLength": 300}},
        "matches": {"type": "array", "maxItems": 8, "items": {"type": "string", "maxLength": 300}},
        "score": {"type": "integer", "minimum": 0, "maximum": 10},
        "revised_prompt": {"type": "string", "maxLength": 1000},
        "negative_additions": {"type": "array", "maxItems": 10, "items": {"type": "string", "maxLength": 60}},
    },
    "required": ["problems", "matches", "score", "revised_prompt", "negative_additions"],
}


# "no watermark", "without text", ... in a positive prompt makes most image
# models draw the very thing, so these phrases are moved to the negative prompt
NEGATION_PATTERN = re.compile(r"^\s*(?:no|without|not|never)\s+(.+?)\s*$", re.IGNORECASE)
# "tail without black tip" -> keep "tail", move "black tip" to the negative
INNER_NEGATION_PATTERN = re.compile(r"^\s*(.+?)\s+(?:without|but no|and no)\s+(.+?)\s*$", re.IGNORECASE)


def split_negations(prompt):
    """Return (prompt without "no X" phrases, list of the X's)."""
    kept_parts, negated_terms = [], []
    # Critics also tack negations on after a dash or a full stop
    # ("... at night. — no outlines, ..."), so split there too.
    for part in re.split(r",|;|\s[—–-]\s|\.\s+(?=(?:no|without|not|never)\b)", prompt, flags=re.IGNORECASE):
        negation = NEGATION_PATTERN.match(part)
        inner_negation = INNER_NEGATION_PATTERN.match(part)
        if negation:
            negated_terms.append(negation.group(1))
        elif inner_negation:
            kept_parts.append(inner_negation.group(1))
            negated_terms.append(inner_negation.group(2))
        elif part.strip():
            kept_parts.append(part.strip())
    return ", ".join(kept_parts), negated_terms


def merge_negative(negative_prompt, new_terms):
    existing = [term.strip() for term in (negative_prompt or "").split(",") if term.strip()]
    for term in new_terms:
        term = term.strip()
        if term and term.lower() not in (known.lower() for known in existing):
            existing.append(term)
    return ", ".join(existing)


def image_dimensions(data):
    """(width, height) from a PNG or JPEG header, or None."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7 or marker == 0xFF:
                i += 1 if marker == 0xFF else 2
                continue
            length = int.from_bytes(data[i + 2:i + 4], "big")
            # SOF0-SOF15, except DHT (C4), JPG (C8) and DAC (CC)
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
            i += 2 + length
    return None


def size_like(dimensions, area=1024 * 1024, step=64):
    """About `area` pixels in the aspect ratio of `dimensions`, sides multiples of `step`."""
    width, height = dimensions
    ratio = width / height
    new_width = max(step, round((area * ratio) ** 0.5 / step) * step)
    new_height = max(step, round((area / ratio) ** 0.5 / step) * step)
    return new_width, new_height


def parse_size(text):
    if text.strip().lower() == "auto":
        return "auto"
    match = re.fullmatch(r"\s*(\d+)\s*[xX]\s*(\d+)\s*", text)
    if not match:
        raise argparse.ArgumentTypeError(f"size must be auto or look like 832x1216, not {text!r}")
    width, height = int(match.group(1)), int(match.group(2))
    if not (64 <= width <= 4096 and 64 <= height <= 4096):
        raise argparse.ArgumentTypeError("width and height must be between 64 and 4096")
    return width, height


def env_default(name, fallback=None):
    return os.environ.get(ENV_PREFIX + name, fallback)


CONFIG_VALUE_TYPES = {
    "ollama_url": str,
    "api_key_file": str,
    "caption_model": str,
    "critic_model": str,
    "critic_tokens": int,
    "style": str,
    "backend": str,
    "comfyui_url": str,
    "invokeai_url": str,
    "template": str,
    "model": str,
    "from_image": str,
    "rounds": int,
    "target_score": int,
    "out": str,
}

# Defaults for every account on the machine (written by the NixOS module);
# the user's own config file overrides them key by key.
SYSTEM_CONFIG_PATH = Path("/etc/image-prompt-loop/config.toml")


def select_config_path(argv):
    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument("--config")
    parsed, _ = pre_parser.parse_known_args(argv)
    requested_path = parsed.config or env_default("CONFIG")
    if requested_path:
        path = Path(requested_path).expanduser()
        if not path.is_file():
            raise SystemExit(f"Configuration file does not exist: {path}")
        return path, True

    config_home = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser()
    path = config_home / "image-prompt-loop" / "config.toml"
    return path, path.is_file()


def load_config_defaults(path, required):
    if not required:
        return {}
    try:
        with path.open("rb") as config_file:
            config = tomllib.load(config_file)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise SystemExit(f"Cannot load configuration file {path}: {error}") from error

    if set(config) - {"defaults"}:
        raise SystemExit("Configuration file only supports a [defaults] table.")
    defaults = config.get("defaults", {})
    if not isinstance(defaults, dict):
        raise SystemExit("Configuration [defaults] must be a table.")
    unknown_keys = set(defaults) - set(CONFIG_VALUE_TYPES)
    if unknown_keys:
        raise SystemExit(f"Unknown configuration key(s): {', '.join(sorted(unknown_keys))}")
    for key, value in defaults.items():
        if type(value) is not CONFIG_VALUE_TYPES[key]:
            expected = CONFIG_VALUE_TYPES[key].__name__
            raise SystemExit(f"Configuration key '{key}' must be a {expected}.")
    if defaults.get("style", "sd") not in CAPTION_STYLES:
        raise SystemExit(f"Invalid configured style: {defaults['style']}")
    if defaults.get("backend", "comfyui") not in ("comfyui", "invokeai"):
        raise SystemExit(f"Invalid configured backend: {defaults['backend']}")
    if defaults.get("rounds", 5) < 1:
        raise SystemExit("Configured rounds must be at least 1.")
    if not 0 <= defaults.get("target_score", 9) <= 10:
        raise SystemExit("Configured target_score must be between 0 and 10.")

    resolved = dict(defaults)
    for key in ("template", "out", "api_key_file"):
        if key in resolved:
            configured_path = Path(resolved[key]).expanduser()
            if not configured_path.is_absolute():
                configured_path = path.parent / configured_path
            resolved[key] = str(configured_path)
    return resolved


def configured_default(config, key, environment_name, fallback):
    if key in config:
        return config[key]
    return env_default(environment_name, fallback) if environment_name else fallback


def log(message):
    print(message, file=sys.stderr, flush=True)


def http_json(url, payload=None, timeout_seconds=600, headers=None):
    data = None if payload is None else json.dumps(payload).encode()
    request_headers = {"Content-Type": "application/json"}
    request_headers.update(headers or {})
    request = urllib.request.Request(url, data=data, headers=request_headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        raise SystemExit(f"HTTP {error.code} from {url}: {error.read().decode(errors='replace')[:2000]}")


def http_bytes(url, timeout_seconds=120):
    with urllib.request.urlopen(url, timeout=timeout_seconds) as response:
        return response.read()


def b64(image_bytes):
    return base64.b64encode(image_bytes).decode()


# ----------------------------------------------------------------- Ollama ---

# Bearer key for the model server, read from this file (--api-key-file); set once in main().
API_KEY_FILE = None
CUT_OFF_PROBLEM = "critic reply was cut off before it finished"
# Token cap for the critic's replies (--critic-tokens). A thinking model spends
# most of it before answering, so it needs far more than the default.
CRITIC_TOKENS = 1500


def ollama_chat(ollama_url, model, system_prompt, user_prompt, images, response_schema=None, temperature=0.2, max_tokens=1500):
    """user_prompt with images, or a list of (text, images) user messages."""
    parts = user_prompt if isinstance(user_prompt, list) else [(user_prompt, images)]
    payload = {
        "model": model,
        "stream": False,
        "keep_alive": "30m",
        # max_tokens is a backstop against runaway generations
        "options": {"temperature": temperature, "num_predict": max_tokens, "repeat_penalty": 1.1},
        "messages": [
            {"role": "system", "content": system_prompt},
            *({"role": "user", "content": text, "images": [b64(image) for image in part_images]} for text, part_images in parts),
        ],
    }
    if response_schema is not None:
        payload["format"] = response_schema
    headers = {}
    api_key_file = API_KEY_FILE
    if api_key_file:
        try:
            api_key = Path(api_key_file).read_text().strip()
        except OSError as error:
            raise SystemExit(f"Cannot read Lemonade API key file {api_key_file}: {error}") from error
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
    # A thinking critic on another machine can take several minutes per review.
    reply = http_json(ollama_url.rstrip("/") + "/api/chat", payload, timeout_seconds=1800, headers=headers)
    return reply["message"]["content"].strip()


def describe_image(ollama_url, model, image_bytes, style):
    return ollama_chat(
        ollama_url,
        model,
        "You are a helpful image captioner.",
        CAPTION_STYLES[style],
        [image_bytes],
        temperature=0.5,
    )


def restyle_goal(style):
    return (
        "GOAL: the generated image should show the same content as the REFERENCE image: the same "
        "subjects and how many there are, their hair, eye and skin colors, build, expressions, "
        "clothing and accessories, poses, held objects, setting, composition and color palette. "
        f"But it must be rendered as: {style}.\n"
        "The REFERENCE's own medium and art style are NOT the target. Translate stylized features "
        "into how they would look in the target style instead of copying them literally. Count "
        "leftovers of the reference's style that the target style would not have (drawn outlines, "
        "flat cel shading, exaggerated eye size or body proportions, painted backgrounds) as problems."
    )


def restyle_first_prompt(ollama_url, model, reference_bytes, style):
    """Ask the critic to describe the reference's content as the target style."""
    instruction = (
        "Write a text-to-image prompt that shows the content of this image (the same subjects, hair, "
        "eye and skin colors, build, expressions, clothing, accessories, poses, setting, framing and "
        f"colors) rendered as: {style}.\n"
        "Describe everything as it would look in that style. Never name the image's own medium or art "
        "style (anime, illustration, drawing, cartoon...) unless the target style is one. Start with the "
        "medium. Write comma-separated phrases, under 120 words, with no negations. Reply with the "
        "prompt only."
    )
    reply = ollama_chat(
        ollama_url, model, "You write prompts for text-to-image models.", instruction, [reference_bytes],
        temperature=0.3, max_tokens=CRITIC_TOKENS,
    )
    prompt = reply.strip().strip('"').strip()
    if not prompt:
        raise SystemExit(
            f"{model} wrote no prompt. A thinking model can use up its tokens before answering: raise --critic-tokens."
        )
    return prompt


def recheck_note(previous_problems):
    """Ask the critic to re-check last round's problems instead of starting afresh."""
    if not previous_problems:
        return ""
    listed = "\n".join(f"- {problem}" for problem in previous_problems)
    return (
        "\n\nPROBLEMS FOUND IN THE PREVIOUS ROUND (the prompt was rewritten to fix them):\n"
        f"{listed}\nCheck each one in the new image: list it again under problems if it is still "
        "visible, under matches if it is fixed. Then look for new problems as usual."
    )


def critique(ollama_url, model, goal, current_prompt, candidate_bytes, reference_bytes=None, restyle=None,
             previous_problems=None):
    if reference_bytes is None:
        images = [candidate_bytes]
        goal_text = f"GOAL (what the image must show):\n{goal}"
        image_note = "The attached image was generated from the current prompt."
    elif restyle:
        return critique_restyle(
            ollama_url, model, restyle, current_prompt, candidate_bytes, reference_bytes, previous_problems
        )
    else:
        images = [reference_bytes, candidate_bytes]
        goal_text = (
            "GOAL: the generated image should look like the REFERENCE image: same subjects, "
            "composition, setting, style and colors."
        )
        image_note = "The first attached image is the REFERENCE. The second was generated from the current prompt."
    user_prompt = (
        f"{goal_text}\n\nCURRENT PROMPT:\n{current_prompt}{recheck_note(previous_problems)}\n\n"
        f"{image_note}\nReview it and answer in JSON."
    )
    schema = critic_schema(current_prompt)
    raw_reply = ollama_chat(ollama_url, model, CRITIC_SYSTEM_PROMPT, user_prompt, images, schema, max_tokens=CRITIC_TOKENS)
    return parse_review(raw_reply, current_prompt, schema)


def critic_schema(current_prompt, first=None):
    """CRITIC_SCHEMA with revised_prompt capped near the current prompt's length.

    first: an extra (name, schema) property the critic must fill before the rest."""
    # The critic ignores "keep the length" and pads revised_prompt with stock
    # quality tags, so cap it relative to the current prompt: room to fix the
    # problems, not room to bury the goal.
    prompt_budget = min(1000, max(2 * len(current_prompt), len(current_prompt) + 250))
    schema = json.loads(json.dumps(CRITIC_SCHEMA))
    schema["properties"]["revised_prompt"]["maxLength"] = prompt_budget
    if first:
        name, property_schema = first
        schema["properties"] = {name: property_schema, **schema["properties"]}
        schema["required"] = [name] + schema["required"]
    return schema


def critique_restyle(ollama_url, model, style, current_prompt, candidate_bytes, reference_bytes, previous_problems=None):
    """Restyle review. Each image goes in its own labelled message, and the
    critic first says what medium the candidate is in: given both images in
    one message, small critics describe the reference's style as the
    candidate's (anime eyes and outlines on a photograph)."""
    messages = [
        ("IMAGE A, the REFERENCE: the content to keep. Its art style is not the target.", [reference_bytes]),
        ("IMAGE B, the CANDIDATE, generated from the current prompt. This is the image you review.", [candidate_bytes]),
        (
            f"{restyle_goal(style)}\n\nCURRENT PROMPT:\n{current_prompt}{recheck_note(previous_problems)}\n\n"
            "First fill candidate_medium from IMAGE B alone: is it a photograph, a 3D render, a painting, "
            "an anime-style drawing...? Then review IMAGE B against IMAGE A's content and the target style. "
            "A style problem must be visible in IMAGE B; never report something only IMAGE A has. "
            "Answer in JSON.",
            [],
        ),
    ]
    schema = critic_schema(current_prompt, ("candidate_medium", {"type": "string", "maxLength": 200}))
    raw_reply = ollama_chat(ollama_url, model, CRITIC_SYSTEM_PROMPT, messages, None, schema, max_tokens=CRITIC_TOKENS)
    review = parse_review(raw_reply, current_prompt, schema)
    review.setdefault("candidate_medium", "")
    return review


def parse_review(raw_reply, current_prompt, schema):
    prompt_budget = schema["properties"]["revised_prompt"]["maxLength"]
    try:
        review = json.loads(raw_reply)
        revised_prompt = review["revised_prompt"].strip()
        if len(revised_prompt) >= prompt_budget - 1 and "," in revised_prompt:
            # Cut off by the cap: drop the half-written last phrase
            review["revised_prompt"] = revised_prompt.rsplit(",", 1)[0]
        return review
    except json.JSONDecodeError:
        # Hit the token limit mid-reply: report it, and keep the current prompt
        log("  (critic reply was cut off; keeping the current prompt this round. A thinking critic needs a larger --critic-tokens)")
        return {
            "problems": [CUT_OFF_PROBLEM],
            "matches": [],
            "score": 0,
            "revised_prompt": current_prompt,
            "negative_additions": [],
        }


# ----------------------------------------------------------- ComfyUI -------


def replace_placeholders(value, replacements):
    """Swap exact-match placeholder strings anywhere in a JSON structure.

    Returns (new_value, set of placeholders found)."""
    found = set()

    def walk(node):
        if isinstance(node, dict):
            return {key: walk(child) for key, child in node.items()}
        if isinstance(node, list):
            return [walk(child) for child in node]
        if isinstance(node, str) and node in replacements:
            found.add(node)
            return replacements[node]
        return node

    return walk(value), found


class ComfyUIBackend:
    """Renders an API-format workflow ("Export (API)" in ComfyUI's menu).

    The workflow must contain the string "%PROMPT%" as the positive prompt.
    Optional: "%NEGATIVE%" for the negative prompt and "%SEED%" for the seed.
    Without "%SEED%", every input named seed or noise_seed is overwritten.
    "%MODEL%" (e.g. as a checkpoint or unet name) takes --model, and
    "%WIDTH%"/"%HEIGHT%" take --size (default 1024x1024)."""

    def __init__(self, base_url, template_path, model=None, size=(1024, 1024)):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.size = size
        self.template = json.loads(Path(template_path).read_text())
        if "nodes" in self.template and "links" in self.template:
            raise SystemExit(
                f"{template_path} is a UI workflow. In ComfyUI use Workflow -> Export (API) instead."
            )
        _, found = replace_placeholders(self.template, {"%MODEL%": ""})
        if found and not model:
            raise SystemExit(f'{template_path} has a "%MODEL%" placeholder: give --model.')

    def render(self, prompt, negative_prompt, seed):
        replacements = {
            "%PROMPT%": prompt,
            "%NEGATIVE%": negative_prompt or "",
            "%SEED%": seed,
            "%WIDTH%": self.size[0],
            "%HEIGHT%": self.size[1],
        }
        if self.model:
            replacements["%MODEL%"] = self.model
        workflow, found = replace_placeholders(self.template, replacements)
        if "%PROMPT%" not in found:
            raise SystemExit('ComfyUI workflow has no "%PROMPT%" string. Put it in the positive prompt node\'s text.')
        if "%SEED%" not in found:
            for node in workflow.values():
                for seed_input in ("seed", "noise_seed"):
                    if isinstance(node.get("inputs", {}).get(seed_input), int):
                        node["inputs"][seed_input] = seed
        queued = http_json(f"{self.base_url}/prompt", {"prompt": workflow, "client_id": str(uuid.uuid4())})
        prompt_id = queued["prompt_id"]
        while True:
            history = http_json(f"{self.base_url}/history/{prompt_id}")
            if prompt_id in history:
                entry = history[prompt_id]
                status = entry.get("status", {})
                if status.get("status_str") == "error":
                    raise SystemExit(f"ComfyUI reported an error: {json.dumps(status)[:2000]}")
                if status.get("completed", True):
                    break
            time.sleep(1)
        images = [
            image
            for node_output in entry.get("outputs", {}).values()
            for image in node_output.get("images", [])
        ]
        # Prefer saved images over previews
        images.sort(key=lambda image: image.get("type") != "output")
        if not images:
            raise SystemExit("ComfyUI finished but the workflow produced no images.")
        query = urllib.parse.urlencode(
            {"filename": images[0]["filename"], "subfolder": images[0].get("subfolder", ""), "type": images[0].get("type", "output")}
        )
        return http_bytes(f"{self.base_url}/view?{query}")


# ---------------------------------------------------------- InvokeAI -------


class InvokeAIBackend:
    """Renders by re-running the graph of an image InvokeAI already generated.

    Pass --from-image with that image's name (shown in the image's info panel
    or URL), or --template with a graph JSON. The prompt and seed nodes are
    found by the ids InvokeAI's own UI gives them ("positive_prompt:…",
    "seed:…")."""

    QUEUE_ID = "default"

    def __init__(self, base_url, template_path=None, from_image=None):
        self.base_url = base_url.rstrip("/")
        if from_image:
            graph = http_json(f"{self.base_url}/api/v1/images/i/{urllib.parse.quote(from_image)}/workflow")["graph"]
        elif template_path:
            graph = json.loads(Path(template_path).read_text())
            graph = graph.get("graph", graph)
        else:
            raise SystemExit("InvokeAI needs --from-image IMAGE_NAME or --template GRAPH.json")
        # The workflow endpoint returns the graph as a JSON string
        self.graph = json.loads(graph) if isinstance(graph, str) else graph
        if not self.graph or "nodes" not in self.graph:
            raise SystemExit("No usable graph found (was that image generated by InvokeAI?).")

    def render(self, prompt, negative_prompt, seed):
        graph = json.loads(json.dumps(self.graph))
        nodes = graph["nodes"]

        prompt_nodes = [n for nid, n in nodes.items() if nid.startswith("positive_prompt:") and "value" in n]
        if not prompt_nodes:
            prompt_nodes = [n for nid, n in nodes.items() if nid.startswith(("pos_prompt:", "positive_conditioning:")) and "prompt" in n]
        if not prompt_nodes:
            raise SystemExit("Couldn't find the positive prompt node in the InvokeAI graph.")
        for node in prompt_nodes:
            node["value" if "value" in node else "prompt"] = prompt

        if negative_prompt is not None:
            negative_nodes = [n for nid, n in nodes.items() if nid.startswith("negative_prompt:") and "value" in n]
            negative_nodes += [n for nid, n in nodes.items() if nid.startswith("neg_prompt:") and "prompt" in n]
            if not negative_nodes:
                log("  (this graph has no negative prompt node; --negative ignored)")
            for node in negative_nodes:
                node["value" if "value" in node else "prompt"] = negative_prompt

        seed_nodes = [n for nid, n in nodes.items() if nid.startswith("seed:") and "value" in n]
        for node in seed_nodes:
            node["value"] = seed
        if not seed_nodes:
            for node in nodes.values():
                if isinstance(node.get("seed"), int):
                    node["seed"] = seed

        # Keep the gallery metadata truthful about what was actually rendered
        for node in nodes.values():
            if node.get("type") == "core_metadata":
                node["positive_prompt"] = prompt
                node["seed"] = seed
                if negative_prompt is not None:
                    node["negative_prompt"] = negative_prompt

        queued = http_json(
            f"{self.base_url}/api/v1/queue/{self.QUEUE_ID}/enqueue_batch",
            {"batch": {"graph": graph, "runs": 1, "origin": "image-prompt-loop"}, "prepend": False},
        )
        item_id = queued["item_ids"][0]
        while True:
            item = http_json(f"{self.base_url}/api/v1/queue/{self.QUEUE_ID}/i/{item_id}")
            if item["status"] == "completed":
                break
            if item["status"] in ("failed", "canceled"):
                raise SystemExit(f"InvokeAI queue item {item['status']}: {item.get('error_message') or ''}")
            time.sleep(1)

        session = item["session"]
        results = session.get("results", {})
        prepared_ids_by_source = session.get("source_prepared_mapping", {})
        # Prefer images from nodes that write to the gallery (not intermediates)
        final_image_names = [
            results[prepared_id]["image"]["image_name"]
            for source_id, node in nodes.items()
            if not node.get("is_intermediate", False)
            for prepared_id in prepared_ids_by_source.get(source_id, [])
            if "image" in results.get(prepared_id, {})
        ]
        any_image_names = [result["image"]["image_name"] for result in results.values() if "image" in result]
        image_names = final_image_names or any_image_names
        if not image_names:
            raise SystemExit("InvokeAI finished but produced no image.")
        return http_bytes(f"{self.base_url}/api/v1/images/i/{urllib.parse.quote(image_names[-1])}/full")


# ---------------------------------------------------------- commands -------


def command_describe(args):
    image_bytes = Path(args.image).read_bytes()
    print(describe_image(args.ollama, args.caption_model, image_bytes, args.style))


def command_refine(args):
    if not args.prompt and not args.reference:
        raise SystemExit("refine needs --prompt, --reference, or both.")
    if args.restyle and not args.reference:
        raise SystemExit("--restyle needs --reference (the image whose content to keep).")
    reference_bytes = Path(args.reference).read_bytes() if args.reference else None
    if args.size == "auto":
        dimensions = image_dimensions(reference_bytes) if reference_bytes else None
        args.size = size_like(dimensions) if dimensions else (1024, 1024)
        if reference_bytes:
            log(f"Image size {args.size[0]}x{args.size[1]}" + (" (reference is not PNG or JPEG)" if not dimensions else ""))
    if args.backend == "comfyui":
        if not args.comfyui:
            raise SystemExit(f"Set --comfyui or {ENV_PREFIX}COMFYUI_URL")
        if not args.template:
            raise SystemExit("ComfyUI needs --template WORKFLOW_API.json")
        backend = ComfyUIBackend(args.comfyui, args.template, args.model, args.size)
    else:
        if not args.invokeai:
            raise SystemExit(f"Set --invokeai or {ENV_PREFIX}INVOKEAI_URL")
        backend = InvokeAIBackend(args.invokeai, args.template, args.from_image)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.prompt:
        current_prompt = args.prompt
    elif args.restyle:
        # The captioner describes the reference in its own style; the critic is
        # asked for the content in the target style instead.
        log(f"Describing reference as '{args.restyle}' with {args.critic_model} ...")
        current_prompt = restyle_first_prompt(args.ollama, args.critic_model, reference_bytes, args.restyle)
    else:
        log(f"Describing reference with {args.caption_model} ...")
        current_prompt = describe_image(args.ollama, args.caption_model, reference_bytes, args.style)
    if args.restyle:
        goal = f"(the reference's content, rendered as: {args.restyle})"
    else:
        goal = args.prompt or "(match the reference image)"
    current_negative = args.negative
    seed = args.seed if args.seed is not None else random.randint(0, 2**31 - 1)

    history = []
    best = None
    for round_number in range(1, args.rounds + 1):
        if args.vary_seed and round_number > 1:
            seed = random.randint(0, 2**31 - 1)
        log(f"\nRound {round_number}/{args.rounds} (seed {seed})\n  prompt: {current_prompt}")
        if current_negative:
            log(f"  negative: {current_negative}")
        image_bytes = backend.render(current_prompt, current_negative, seed)
        image_path = out_dir / f"round-{round_number:02d}.png"
        image_path.write_bytes(image_bytes)

        review = critique(
            args.ollama, args.critic_model, goal, current_prompt, image_bytes, reference_bytes, args.restyle,
            # (a cut-off reply's placeholder problem is not worth re-checking)
            [p for p in history[-1]["problems"] if p != CUT_OFF_PROBLEM] if history else None,
        )
        if review.get("candidate_medium"):
            log(f"  critic sees: {review['candidate_medium']}")
        log(f"  score: {review['score']}/10")
        for problem in review["problems"]:
            log(f"  - {problem}")

        record = {
            "round": round_number,
            "seed": seed,
            "prompt": current_prompt,
            "negative": current_negative,
            "image": image_path.name,
            "score": review["score"],
            "problems": review["problems"],
            "matches": review["matches"],
            "revised_prompt": review["revised_prompt"],
            "negative_additions": review["negative_additions"],
        }
        if "candidate_medium" in review:
            record["candidate_medium"] = review["candidate_medium"]
        history.append(record)
        if best is None or record["score"] > best["score"]:
            best = record
        log_data = {
            "goal": goal,
            "reference": str(Path(args.reference).resolve()) if args.reference else None,
            "restyle": args.restyle,
            "model": args.model,
            "best": best,
            "rounds": history,
        }
        (out_dir / "log.json").write_text(json.dumps(log_data, indent=2))

        if review["score"] >= args.target_score:
            log(f"  reached target score {args.target_score}")
            break
        revised_prompt, negated_terms = split_negations(review["revised_prompt"])
        current_prompt = revised_prompt or current_prompt
        current_negative = merge_negative(current_negative, review["negative_additions"] + negated_terms)

    log(f"\nBest: round {best['round']}, score {best['score']}/10 -> {out_dir / best['image']}")
    if best["negative"]:
        log(f"Best negative prompt: {best['negative']}")
    print(best["prompt"])


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    config_path, config_exists = select_config_path(argv)
    config_defaults = {
        **load_config_defaults(SYSTEM_CONFIG_PATH, SYSTEM_CONFIG_PATH.is_file()),
        **load_config_defaults(config_path, config_exists),
    }

    # Shared options go on every subcommand, so they can be given after it
    # (image-prompt-loop describe --style booru photo.png)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=str(config_path), help="TOML configuration file")
    common.add_argument(
        "--ollama",
        default=configured_default(config_defaults, "ollama_url", "OLLAMA_URL", "http://localhost:11434"),
        help="Ollama-compatible URL",
    )
    common.add_argument(
        "--api-key-file",
        default=configured_default(config_defaults, "api_key_file", "API_KEY_FILE", None),
        help="file holding the model server's bearer key",
    )
    common.add_argument(
        "--caption-model",
        default=configured_default(
            config_defaults, "caption_model", "CAPTION_MODEL", "aha2025/llama-joycaption-beta-one-hf-llava:Q6_K"
        ),
        help="vision model for image -> prompt",
    )
    common.add_argument(
        "--critic-model",
        default=configured_default(config_defaults, "critic_model", "CRITIC_MODEL", "qwen3-vl:30b-a3b-instruct"),
        help="vision model that reviews images and rewrites prompts",
    )
    common.add_argument(
        "--critic-tokens",
        type=int,
        default=configured_default(config_defaults, "critic_tokens", "CRITIC_TOKENS", 1500),
        help="token cap for each critic reply (default 1500; a thinking model needs about 12000)",
    )
    common.add_argument(
        "--style",
        choices=sorted(CAPTION_STYLES),
        default=configured_default(config_defaults, "style", "STYLE", "sd"),
        help="prompt style for image -> prompt (default sd)",
    )

    parser = argparse.ArgumentParser(prog="image-prompt-loop", description=__doc__.split("\n\n")[0])
    subcommands = parser.add_subparsers(dest="command", required=True)

    describe = subcommands.add_parser("describe", parents=[common], help="write a prompt that would reproduce an image")
    describe.add_argument("image")
    describe.set_defaults(handler=command_describe)

    refine = subcommands.add_parser("refine", parents=[common], help="render, critique and rewrite the prompt in a loop")
    refine.add_argument("--prompt", help="what the image should show (the goal; kept for every round)")
    refine.add_argument("--reference", help="image to imitate; without --prompt it is described first")
    refine.add_argument(
        "--restyle",
        metavar="STYLE",
        help='keep the reference\'s content but render it as STYLE (e.g. "a realistic photograph"); needs --reference',
    )
    refine.add_argument(
        "--model",
        default=configured_default(config_defaults, "model", "MODEL", None),
        help='ComfyUI: model name for the workflow\'s "%%MODEL%%" placeholder',
    )
    refine.add_argument(
        "--size",
        type=parse_size,
        default="auto",
        metavar="WxH|auto",
        help='ComfyUI: image size for the workflow\'s "%%WIDTH%%"/"%%HEIGHT%%" placeholders; '
        "auto (default) is about a megapixel in the reference's aspect ratio, or 1024x1024",
    )
    refine.add_argument("--negative", help="negative prompt (fixed across rounds)")
    refine.add_argument(
        "--backend",
        choices=["comfyui", "invokeai"],
        default=configured_default(config_defaults, "backend", "BACKEND", "comfyui"),
    )
    refine.add_argument(
        "--comfyui",
        default=configured_default(config_defaults, "comfyui_url", "COMFYUI_URL", None),
        help="ComfyUI URL",
    )
    refine.add_argument(
        "--invokeai",
        default=configured_default(config_defaults, "invokeai_url", "INVOKEAI_URL", None),
        help="InvokeAI URL",
    )
    refine.add_argument(
        "--template",
        default=configured_default(config_defaults, "template", None, None),
        help="ComfyUI API-format workflow, or an InvokeAI graph JSON",
    )
    refine.add_argument(
        "--from-image",
        default=configured_default(config_defaults, "from_image", None, None),
        help="InvokeAI: reuse the graph of this gallery image",
    )
    refine.add_argument("--rounds", type=int, default=configured_default(config_defaults, "rounds", None, 5))
    refine.add_argument(
        "--target-score", type=int, default=configured_default(config_defaults, "target_score", None, 9)
    )
    refine.add_argument("--seed", type=int, help="fixed seed (default: random, then kept for every round)")
    refine.add_argument("--vary-seed", action="store_true", help="new seed every round instead of a fixed one")
    refine.add_argument(
        "--out",
        default=configured_default(
            config_defaults, "out", None, f"image-prompt-loop-{time.strftime('%Y%m%d-%H%M%S')}"
        ),
    )
    refine.set_defaults(handler=command_refine)

    args = parser.parse_args(argv)
    global API_KEY_FILE, CRITIC_TOKENS
    API_KEY_FILE = args.api_key_file
    CRITIC_TOKENS = args.critic_tokens
    args.handler(args)


if __name__ == "__main__":
    main()
