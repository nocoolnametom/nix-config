"""Three-way merge of Nix-declared defaults into a config file a web UI also edits.

Nix declares defaults; a dashboard (or a person) may change any of them. On
every run, for each leaf key in the defaults:

  * key missing from the file            -> write the Nix value
  * file value == value Nix wrote last   -> nobody touched it: write the new
                                            Nix value (so Nix changes land)
  * file value differs from both         -> the UI changed it: keep it, and
                                            report it as an override
A key Nix used to declare and no longer does is removed if the file still has
the value Nix wrote, and left alone otherwise. `--pinned` values always win
(for settings that must not drift).

What Nix last wrote is kept in a state file next to the config. Without one
(first run), a differing file value is kept, since there is no telling whether
a person chose it.

Dicts are merged key by key; anything else (lists included) is one leaf.
"""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

MISSING = object()


def _strip_jsonc(text: str) -> str:
    """Remove the JSONC extras a strict JSON parser rejects: ``//`` and
    ``/* */`` comments, and trailing commas. VS Code's settings.json is JSONC
    and it writes both. Quoted strings are respected, so a ``//`` inside a
    value is not treated as a comment. The result is parsed as strict JSON; on
    rewrite the file is written as strict JSON, so any comments that were there
    are lost (the state file, not the file text, carries a user's edits)."""
    # Pass 1: drop comments, string-aware.
    out = []
    i, n = 0, len(text)
    in_string = False
    while i < n:
        c = text[i]
        if in_string:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_string = False
            i += 1
            continue
        if c == '"':
            in_string = True
            out.append(c)
            i += 1
            continue
        if c == "/" and i + 1 < n:
            if text[i + 1] == "/":
                i += 2
                while i < n and text[i] != "\n":
                    i += 1
                continue
            if text[i + 1] == "*":
                i += 2
                while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                    i += 1
                if i + 1 >= n:
                    raise ValueError("unterminated JSONC block comment")
                out.append(" ")
                i += 2
                continue
        out.append(c)
        i += 1
    text = "".join(out)
    # Pass 2: drop trailing commas (a comma whose next non-space char is } or ]).
    out = []
    in_string = False
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if in_string:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_string = False
            i += 1
            continue
        if c == '"':
            in_string = True
            out.append(c)
            i += 1
            continue
        if c == ",":
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            if j < n and text[j] in "}]":
                i += 1
                continue
        out.append(c)
        i += 1
    return "".join(out)


def load(path: Path, fmt: str):
    if not path.exists():
        return {}
    text = path.read_text()
    if not text.strip():
        return {}
    if fmt == "yaml":
        import yaml

        return yaml.safe_load(text) or {}
    return json.loads(_strip_jsonc(text))


def dump(data, fmt: str) -> str:
    if fmt == "yaml":
        import yaml

        return yaml.safe_dump(data, default_flow_style=False, sort_keys=False)
    return json.dumps(data, indent=2) + "\n"


def atomic_write(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def merge(current: dict, new: dict, last, path: str, notes: list) -> dict:
    """Apply `new` defaults to `current`, knowing Nix last wrote `last`."""
    result = dict(current)
    last = last if isinstance(last, dict) else {}
    for key, value in new.items():
        here = f"{path}.{key}" if path else key
        have = result.get(key, MISSING)
        before = last.get(key, MISSING)
        if isinstance(value, dict) and (have is MISSING or isinstance(have, dict)):
            result[key] = merge({} if have is MISSING else have, value, before, here, notes)
        elif have is MISSING or have == before:
            result[key] = value
        elif have != value:
            notes.append(f"override {here}: keeping {json.dumps(have)} (Nix default {json.dumps(value)})")
    for key, before in last.items():
        if key in new or key not in result:
            continue
        here = f"{path}.{key}" if path else key
        if result[key] == before:
            del result[key]
        else:
            notes.append(f"retired {here}: Nix no longer declares it; keeping {json.dumps(result[key])}")
    return result


def pin(current: dict, pinned: dict) -> dict:
    result = dict(current)
    for key, value in pinned.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = pin(result[key], value)
        else:
            result[key] = value
    return result


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("file", type=Path, help="config file to update")
    p.add_argument("--defaults", type=Path, required=True, help="JSON file of Nix defaults")
    p.add_argument("--pinned", type=Path, help="JSON file of values that always win")
    p.add_argument("--state", type=Path, help="where to record what Nix wrote (default: <dir>/.<name>.nix-state.json)")
    p.add_argument("--format", choices=["yaml", "json"], help="file format (default: from the extension)")
    p.add_argument("--mode", default="600", help="octal file mode for a rewritten file (default 600)")
    p.add_argument("--check", action="store_true", help="only report overrides; write nothing")
    args = p.parse_args()

    fmt = args.format or ("yaml" if args.file.suffix in (".yaml", ".yml") else "json")
    state_path = args.state or args.file.with_name(f".{args.file.name}.nix-state.json")
    defaults = json.loads(args.defaults.read_text())
    pinned = json.loads(args.pinned.read_text()) if args.pinned else {}
    try:
        current = load(args.file, fmt)
    except ValueError as err:
        # json.JSONDecodeError and UnicodeDecodeError are both ValueErrors. A
        # live file we cannot parse is left exactly as it is: report loudly and
        # write nothing (neither the file nor the state).
        print(f"{args.file}: cannot parse as {fmt} ({err}); leaving it untouched", file=sys.stderr)
        return 1
    last = json.loads(state_path.read_text()) if state_path.exists() else None

    notes: list = []
    merged = pin(merge(current, defaults, last, "", notes), pinned)

    for note in notes:
        print(f"{args.file}: {note}")
    if args.check:
        return 0
    if merged != current:
        atomic_write(args.file, dump(merged, fmt), int(args.mode, 8))
        print(f"{args.file}: updated from Nix defaults")
    atomic_write(state_path, json.dumps(defaults, indent=2) + "\n", 0o600)
    return 0


if __name__ == "__main__":
    sys.exit(main())
