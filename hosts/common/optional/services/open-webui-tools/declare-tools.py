"""Install Nix-declared tools into a running Open WebUI, attach them to models,
and set the models' capabilities and system prompts.

Run with Open WebUI's own Python and environment (same DATA_DIR and database),
after the server is up. Nix's changes land unless the web UI changed the same
thing: a tool edited in the UI keeps its code, a tool removed from a model in
the UI stays removed, and a capability or system prompt changed in the UI
after Nix set it keeps the UI's value. What Nix last wrote is recorded in
$DATA_DIR/nix-declared-tools.json.

Argument: a JSON file with
  tools:      [{id, name, description, source, forVisionModels, models}]
  chatModels: model ids Open WebUI lists from Lemonade
  lemonade:   [{prefix, base}]  Lemonade servers, by model-id prefix
  healthUrl:  Open WebUI's /health
  capabilities: {allModels, visionModels, textModels, models}: capability
              name -> bool for every chat model, those Lemonade labels
              `vision`, those it doesn't, and per model id (applied in that
              order, later winning)
  systemPrompts: model id -> system prompt
  functions:  [{id, name, description, source, models, valves}]: functions
              (filters and the like), switched on when first installed,
              attached to the listed models as filters, with Nix's valves
  workspaceModels: model id -> {name, base_model_id, params, meta}:
              workspace models, created private to the admin; each name,
              base model and top-level params/meta key is Nix's unless the
              web UI changed it after Nix set it
  skills:     [{id, name, description, content}]: workspace skills, every
              user may use; a skill edited in the UI keeps its text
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


async def upsert_skill(skill, owner_id, state):
    from open_webui.models.skills import SkillForm, Skills

    wanted = {k: skill[k] for k in ("name", "description", "content")}
    record = state["skills"].get(skill["id"])
    existing = await Skills.get_skill_by_id(skill["id"])
    if existing is not None:
        current = {"name": existing.name, "description": existing.description or "", "content": existing.content}
        if current == wanted:
            state["skills"][skill["id"]] = sha(json.dumps(wanted, sort_keys=True))
            return
        if record is None or sha(json.dumps(current, sort_keys=True)) != record:
            log(f"skill {skill['id']}: changed in the web UI, leaving it alone")
            return
        await Skills.update_skill_by_id(skill["id"], {**wanted, "commit_message": "Updated from Nix"}, user_id=owner_id)
        log(f"skill {skill['id']}: updated from Nix")
    else:
        form = SkillForm(
            id=skill["id"],
            **wanted,
            commit_message="Installed from Nix",
            # Every user's models may load it.
            access_grants=[{"principal_type": "user", "principal_id": "*", "permission": "read"}],
        )
        await Skills.insert_new_skill(owner_id, form)
        log(f"skill {skill['id']}: installed")
    state["skills"][skill["id"]] = sha(json.dumps(wanted, sort_keys=True))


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


# What Open WebUI stores for a model saved in the UI without changes; filled in
# before Nix sets some, since a stored capabilities object is taken as a whole.
DEFAULT_CAPABILITIES = {
    name: True
    for name in [
        "vision",
        "file_upload",
        "web_search",
        "image_generation",
        "video_generation",
        "code_interpreter",
        "terminal",
        "citations",
        "status_updates",
        "memory",
        "builtin_tools",
    ]
}


def wanted_capabilities(cfg, vision, unknown):
    """Capability name -> bool, by model id, as Nix declares them."""
    caps = cfg.get("capabilities") or {}
    wanted = {}
    for model_id in cfg["chatModels"]:
        values = dict(caps.get("allModels") or {})
        if model_id not in unknown:
            values.update(caps.get("visionModels" if model_id in vision else "textModels") or {})
        wanted[model_id] = values
    for model_id, values in (caps.get("models") or {}).items():
        wanted.setdefault(model_id, {}).update(values)
    return {m: v for m, v in wanted.items() if v}


async def set_capabilities(wanted, state):
    from open_webui.internal.db import get_async_db_context
    from open_webui.models.models import Model

    written = state["capabilities"]
    for model_id, values in sorted(wanted.items()):
        async with get_async_db_context() as session:
            model = await session.get(Model, model_id)
            if model is None:
                # Creating the row would change the model's access; leave that to the UI.
                log(f"capabilities: {model_id} has no settings in Open WebUI yet; skipped")
                continue
            meta = dict(model.meta or {})
            current = dict(meta.get("capabilities") or DEFAULT_CAPABILITIES)
            record = written.setdefault(model_id, {})
            changed = []
            for name, value in sorted(values.items()):
                if name in record and current.get(name, True) != record[name]:
                    continue  # switched in the web UI since Nix set it
                if current.get(name) != value:
                    current[name] = value
                    changed.append(f"{name}={'on' if value else 'off'}")
                record[name] = value
            for name in list(record):
                if name not in values:
                    del record[name]  # no longer declared: the stored value stays as it is
            if changed:
                meta["capabilities"] = current
                model.meta = meta
                model.updated_at = int(time.time())
                await session.commit()
                log(f"capabilities: {model_id}: {', '.join(changed)}")
    for model_id in [m for m in written if m not in wanted or not written[m]]:
        del written[model_id]


async def set_system_prompts(wanted, state):
    from open_webui.internal.db import get_async_db_context
    from open_webui.models.models import Model

    written = state["systemPrompts"]  # model id -> sha of what Nix last wrote
    for model_id, text in sorted(wanted.items()):
        async with get_async_db_context() as session:
            model = await session.get(Model, model_id)
            if model is None:
                log(f"system prompt: {model_id} has no settings in Open WebUI yet; skipped")
                continue
            params = dict(model.params or {})
            current = params.get("system") or ""
            if model_id in written and sha(current) != written[model_id]:
                continue  # edited in the web UI since Nix set it
            written[model_id] = sha(text)
            if current != text:
                params["system"] = text
                model.params = params
                model.updated_at = int(time.time())
                await session.commit()
                log(f"system prompt: {model_id}: set")
    for model_id in [m for m in written if m not in wanted]:
        del written[model_id]  # no longer declared: the stored prompt stays as it is


async def upsert_function(function, owner_id, state):
    from open_webui.config import CACHE_DIR
    from open_webui.models.functions import FunctionForm, FunctionMeta, Functions
    from open_webui.utils.plugin import load_function_module_by_id, replace_imports

    with open(function["source"], encoding="utf-8") as f:
        content = replace_imports(f.read())
    record = state["functions"].setdefault(function["id"], {})
    existing = await Functions.get_function_by_id(function["id"])

    if existing is not None and existing.content != content:
        if "content" not in record or sha(existing.content) != record["content"]:
            log(f"{function['id']}: changed in the web UI, leaving its code alone")
            content = None
    if content is not None and (existing is None or existing.content != content):
        module, kind, frontmatter, _ = await load_function_module_by_id(function["id"], content=content)
        meta = FunctionMeta(description=function["description"], manifest=frontmatter)
        meta.toggle = kind == "filter" and bool(getattr(module, "toggle", False))
        if existing is None:
            form = FunctionForm(id=function["id"], name=function["name"], content=content, meta=meta)
            await Functions.insert_new_function(owner_id, kind, form, module=module)
            # Switched on once; switched off in the web UI later, it stays off.
            await Functions.update_function_by_id(function["id"], {"is_active": True})
            log(f"{function['id']}: installed")
        else:
            await Functions.update_function_by_id(
                function["id"],
                {"name": function["name"], "content": content, "type": kind, "meta": meta.model_dump()},
                user_id=owner_id,
                module=module,
            )
            log(f"{function['id']}: updated from Nix")
        (CACHE_DIR / "functions" / function["id"]).mkdir(parents=True, exist_ok=True)
    if content is not None:
        record["content"] = sha(content)

    # Valves: each key is Nix's unless the web UI changed it after Nix set it.
    wanted = function.get("valves") or {}
    if wanted:
        current = dict(await Functions.get_function_valves_by_id(function["id"]) or {})
        written = record.setdefault("valves", {})
        changed = []
        for name, value in sorted(wanted.items()):
            if name in written and sha(json.dumps(current.get(name))) != written[name]:
                continue
            if current.get(name) != value:
                current[name] = value
                changed.append(name)
            written[name] = sha(json.dumps(value))
        if changed:
            await Functions.update_function_valves_by_id(function["id"], current)
            log(f"{function['id']}: valves set: {', '.join(changed)}")
    return True


async def attach_filter(function_id, model_ids, state):
    from open_webui.internal.db import get_async_db_context
    from open_webui.models.models import Model

    attached = state["filtersAttached"]
    for model_id in sorted(model_ids):
        if function_id in attached.get(model_id, []):
            continue  # attached once already; if it is gone, the web UI removed it
        async with get_async_db_context() as session:
            model = await session.get(Model, model_id)
            if model is None:
                log(f"{function_id}: {model_id} has no settings in Open WebUI yet; skipped")
                continue
            meta = dict(model.meta or {})
            ids = list(meta.get("filterIds") or [])
            if function_id not in ids:
                meta["filterIds"] = ids + [function_id]
                model.meta = meta
                model.updated_at = int(time.time())
                await session.commit()
                log(f"{function_id}: attached to {model_id}")
        attached.setdefault(model_id, []).append(function_id)


def model_fields(model):
    """The parts of a workspace model Nix owns, each tracked on its own."""
    fields = {"name": model.get("name"), "base_model_id": model.get("base_model_id")}
    for part in ("params", "meta"):
        for key, value in (model.get(part) or {}).items():
            fields[f"{part}.{key}"] = value
    return fields


async def upsert_workspace_models(wanted, owner_id, state):
    from open_webui.internal.db import get_async_db_context
    from open_webui.models.models import Model, ModelForm, Models

    written = state["workspaceModels"]
    for model_id, model in sorted(wanted.items()):
        fields = model_fields(model)
        record = written.setdefault(model_id, {})
        existing = await Models.get_model_by_id(model_id)
        if existing is None:
            if record:
                log(f"model {model_id}: deleted in the web UI; not recreating it")
                continue
            form = ModelForm(
                id=model_id,
                base_model_id=model["base_model_id"],
                name=model["name"],
                params=model.get("params") or {},
                meta=model.get("meta") or {},
                access_grants=[],  # private to the admin; share it in the web UI
            )
            await Models.insert_new_model(form, owner_id)
            written[model_id] = {k: sha(json.dumps(v, sort_keys=True)) for k, v in fields.items()}
            log(f"model {model_id}: created")
            continue
        async with get_async_db_context() as session:
            row = await session.get(Model, model_id)
            params, meta = dict(row.params or {}), dict(row.meta or {})
            current = {"name": row.name, "base_model_id": row.base_model_id}
            current.update({f"params.{k}": v for k, v in params.items()})
            current.update({f"meta.{k}": v for k, v in meta.items()})
            changed, kept = [], []
            for field, value in fields.items():
                now = current.get(field)
                if field not in record and now is not None and now != value:
                    # Made before Nix declared it: its own value stays, as if changed in the UI.
                    record[field] = sha(json.dumps(value, sort_keys=True))
                    kept.append(field)
                    continue
                if field in record and sha(json.dumps(now, sort_keys=True)) != record[field]:
                    continue  # changed in the web UI since Nix set it
                if now != value:
                    part, _, key = field.partition(".")
                    if part == "params":
                        params[key] = value
                    elif part == "meta":
                        meta[key] = value
                    else:
                        setattr(row, field, value)
                    changed.append(field)
                record[field] = sha(json.dumps(value, sort_keys=True))
            for field in [f for f in record if f not in fields]:
                del record[field]  # no longer declared: the stored value stays as it is
            if changed:
                row.params, row.meta = params, meta
                row.updated_at = int(time.time())
                await session.commit()
                log(f"model {model_id}: set {', '.join(changed)}")
            if kept:
                log(f"model {model_id}: kept its own {', '.join(kept)} (differs from Nix)")
    for model_id in [m for m in written if m not in wanted]:
        del written[model_id]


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
    state.setdefault("capabilities", {})
    state.setdefault("systemPrompts", {})
    state.setdefault("functions", {})
    state.setdefault("filtersAttached", {})
    state.setdefault("workspaceModels", {})
    state.setdefault("skills", {})

    owner = await Users.get_super_admin_user()
    if owner is None:
        log("no admin account yet; nothing to do until one exists")
        return

    caps = cfg.get("capabilities") or {}
    needs_labels = any(t["forVisionModels"] for t in cfg["tools"]) or caps.get("visionModels") or caps.get("textModels")
    vision, unknown = vision_models(cfg) if needs_labels else (set(), set())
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

    for function in cfg.get("functions") or []:
        try:
            await upsert_function(function, owner.id, state)
        except Exception as e:
            log(f"{function['id']}: could not install: {e}")
            failed = True
            continue

    # Workspace models before attaching filters, so a filter can go on a model made here.
    try:
        await upsert_workspace_models(cfg.get("workspaceModels") or {}, owner.id, state)
    except Exception as e:
        log(f"workspace models: {e}")
        failed = True
    for function in cfg.get("functions") or []:
        await attach_filter(function["id"], set(function.get("models") or []), state)
    for skill in cfg.get("skills") or []:
        try:
            await upsert_skill(skill, owner.id, state)
        except Exception as e:
            log(f"skill {skill['id']}: could not install: {e}")
            failed = True

    await set_capabilities(wanted_capabilities(cfg, vision, unknown), state)
    await set_system_prompts(cfg.get("systemPrompts") or {}, state)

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
