"""Install Nix-declared tools into a running Open WebUI and attach them to models.

Run with Open WebUI's own Python and environment (same DATA_DIR and database),
after the server is up. Nix's changes land unless the web UI changed the same
thing: a tool edited in the UI keeps its code, and a tool removed from a model
in the UI stays removed. What Nix last wrote is recorded in
$DATA_DIR/nix-declared-tools.json.

Argument: a JSON file with
  tools:      [{id, name, description, source, forVisionModels, models}]
  chatModels: model ids Open WebUI lists from Lemonade
  lemonade:   [{prefix, base}]  Lemonade servers, by model-id prefix
  healthUrl:  Open WebUI's /health
"""

import asyncio
import hashlib
import json
import os
import sys
import time
import urllib.request


def log(message):
    print(f"open-webui-declared-tools: {message}", flush=True)


def use_open_webui_path(wrapped):
    """Load the module path of Open WebUI's own launcher (bin/.open-webui-wrapped).

    The server's path is the list its Python wrapper adds with
    site.addsitedir; recomputing it in Nix misses some (torch, and the
    optional extras' outputs), so take the same list.
    """
    import re
    import site

    with open(wrapped, encoding="utf-8") as f:
        dirs = re.findall(r"'(/nix/store/[^']+/site-packages)'", f.read())
    if not dirs:
        raise SystemExit(f"open-webui-declared-tools: no site-packages paths in {wrapped}")
    for d in dirs:
        site.addsitedir(d)


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def wait_for_health(url, timeout=600):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                if response.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(3)
    return False


def lemonade_labels(base, key):
    request = urllib.request.Request(
        base.rstrip("/") + "/models",
        headers={"Authorization": f"Bearer {key}"} if key else {},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return {m["id"]: set(m.get("labels") or []) for m in json.load(response)["data"]}


def vision_models(cfg):
    """Chat models whose Lemonade labels them `vision`, and those it couldn't check."""
    key = (os.environ.get("OPENAI_API_KEYS") or "").split(";")[0]
    sources = sorted(cfg["lemonade"], key=lambda s: -len(s["prefix"]))
    labels, unreachable = {}, set()
    vision, unknown = set(), set()
    for model_id in cfg["chatModels"]:
        source = next((s for s in sources if model_id.startswith(s["prefix"])), None)
        if source is None:
            unknown.add(model_id)
            continue
        base = source["base"]
        if base not in labels and base not in unreachable:
            try:
                labels[base] = lemonade_labels(base, key)
            except Exception as e:
                log(f"could not list models at {base}: {e}")
                unreachable.add(base)
        if base in unreachable:
            unknown.add(model_id)
            continue
        name = model_id[len(source["prefix"]) :]
        if "vision" in labels[base].get(name, set()):
            vision.add(model_id)
    return vision, unknown


async def upsert_tool(tool, owner_id, state):
    from open_webui.config import CACHE_DIR
    from open_webui.models.tools import ToolForm, ToolMeta, Tools
    from open_webui.utils.plugin import load_tool_module_by_id, replace_imports
    from open_webui.utils.tools import get_tool_specs

    with open(tool["source"], encoding="utf-8") as f:
        content = replace_imports(f.read())
    record = state["tools"].get(tool["id"])
    existing = await Tools.get_tool_by_id(tool["id"])

    if existing is not None:
        if existing.content == content:
            state["tools"][tool["id"]] = {"content": sha(content)}
            return True
        if record is None or sha(existing.content) != record["content"]:
            log(f"{tool['id']}: changed in the web UI, leaving its code alone")
            return True

    module, frontmatter, _ = await load_tool_module_by_id(tool["id"], content=content)
    meta = ToolMeta(
        description=tool["description"],
        manifest=frontmatter,
        has_user_valves=hasattr(module, "UserValves"),
    )
    specs = get_tool_specs(module)
    if existing is None:
        form = ToolForm(
            id=tool["id"],
            name=tool["name"],
            content=content,
            meta=meta,
            # Every user may use it; the tool itself only opens the caller's own files.
            access_grants=[{"principal_type": "user", "principal_id": "*", "permission": "read"}],
        )
        await Tools.insert_new_tool(owner_id, form, specs, module=module)
        log(f"{tool['id']}: installed")
    else:
        await Tools.update_tool_by_id(
            tool["id"],
            {"name": tool["name"], "content": content, "specs": specs, "meta": meta.model_dump()},
            user_id=owner_id,
            module=module,
        )
        log(f"{tool['id']}: updated from Nix")
    (CACHE_DIR / "tools" / tool["id"]).mkdir(parents=True, exist_ok=True)
    state["tools"][tool["id"]] = {"content": sha(content)}
    return True


async def attach(tool_id, model_ids, state):
    from open_webui.internal.db import get_async_db_context
    from open_webui.models.models import Model

    attached = state["attached"]
    for model_id in sorted(model_ids):
        if tool_id in attached.get(model_id, []):
            continue  # attached once already; if it is gone, the web UI removed it
        async with get_async_db_context() as session:
            model = await session.get(Model, model_id)
            if model is None:
                # Creating the row would change the model's access; leave that to the UI.
                log(f"{tool_id}: {model_id} has no settings in Open WebUI yet; skipped")
                continue
            meta = dict(model.meta or {})
            tool_ids = list(meta.get("toolIds") or [])
            if tool_id not in tool_ids:
                meta["toolIds"] = tool_ids + [tool_id]
                model.meta = meta
                model.updated_at = int(time.time())
                await session.commit()
                log(f"{tool_id}: attached to {model_id}")
        attached.setdefault(model_id, []).append(tool_id)


async def main(cfg):
    from open_webui.models.users import Users

    state_file = os.path.join(os.environ["DATA_DIR"], "nix-declared-tools.json")
    try:
        with open(state_file, encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        state = {}
    state.setdefault("tools", {})
    state.setdefault("attached", {})

    owner = await Users.get_super_admin_user()
    if owner is None:
        log("no admin account yet; nothing to do until one exists")
        return

    vision, unknown = vision_models(cfg) if any(t["forVisionModels"] for t in cfg["tools"]) else (set(), set())
    if unknown:
        log(f"could not tell whether these see images: {', '.join(sorted(unknown))}")

    failed = False
    for tool in cfg["tools"]:
        try:
            await upsert_tool(tool, owner.id, state)
        except Exception as e:
            log(f"{tool['id']}: could not install: {e}")
            failed = True
            continue
        targets = set(tool["models"]) | (vision if tool["forVisionModels"] else set())
        await attach(tool["id"], targets, state)

    tmp = state_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    os.replace(tmp, state_file)
    return not failed


if __name__ == "__main__":
    use_open_webui_path(os.environ["OPEN_WEBUI_WRAPPED"])
    with open(sys.argv[1], encoding="utf-8") as f:
        config = json.load(f)
    # Importing open_webui requires the secret key; `open-webui serve` reads
    # it from .webui_secret_key in its working directory (the state directory,
    # this unit's too) when it is not in the environment.
    if not os.environ.get("WEBUI_SECRET_KEY") and os.path.exists(".webui_secret_key"):
        with open(".webui_secret_key", encoding="utf-8") as f:
            os.environ["WEBUI_SECRET_KEY"] = f.read()
    if not wait_for_health(config["healthUrl"]):
        log("Open WebUI did not come up; giving up until its next start")
        sys.exit(1)
    # A tool that could not be installed fails the unit, so it alerts.
    if asyncio.run(main(config)) is False:
        sys.exit(1)
