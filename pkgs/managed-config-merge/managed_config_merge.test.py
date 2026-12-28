"""Offline tests for managed_config_merge.py, driven the way home.activation
runs it against a VS Code settings.json: a Nix baseline (--defaults) merged
into a writable file, with a state file written beside it.

Everything runs in a temporary directory that stands in for ~/.config/Code/User,
so there is no live editor and no network. The settings.json cases are JSON, and
the tool imports PyYAML lazily, so only the Python standard library is needed.

Run:
  python3 -I pkgs/managed-config-merge/managed_config_merge.test.py
"""
import contextlib
import io
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE]
import managed_config_merge as mcm  # noqa: E402

SETTINGS = "settings.json"
STATE = ".settings.json.nix-state.json"


def run(*argv):
    """Invoke the tool's main() with argv set, capturing stdout+stderr."""
    out = io.StringIO()
    old = sys.argv
    sys.argv = ["managed-config-merge", *argv]
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                code = mcm.main()
            except SystemExit as e:
                code = e.code if e.code is not None else 0
            except Exception as e:  # the pre-JSONC tool raises here
                code = 1
                out.write(f"EXCEPTION: {type(e).__name__}: {e}\n")
    finally:
        sys.argv = old
    return code, out.getvalue()


def merge(user, baseline, *extra):
    settings = os.path.join(user, SETTINGS)
    return run("--defaults", baseline, "--format", "json", *extra, settings)


def reset(user):
    for name in (SETTINGS, STATE):
        p = os.path.join(user, name)
        if os.path.exists(p):
            os.remove(p)


def write_baseline(tmp, obj, name):
    p = os.path.join(tmp, name)
    with open(p, "w") as f:
        json.dump(obj, f)
    return p


def read_json(path):
    with open(path) as f:
        return json.load(f)


def write_json(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f)


with tempfile.TemporaryDirectory() as tmp:
    user = os.path.join(tmp, "User")
    os.makedirs(user, exist_ok=True)
    settings = os.path.join(user, SETTINGS)
    state = os.path.join(user, STATE)

    # --- 1. seed a missing file from the baseline -------------------------
    reset(user)
    assert not os.path.exists(settings)
    base = {"editor.fontSize": 14, "workbench.colorTheme": "Default Dark"}
    b = write_baseline(tmp, base, "b1.json")
    code, out = merge(user, b)
    assert code == 0, out
    assert read_json(settings) == base, "seeded settings should equal the baseline"
    assert os.path.exists(state), "state file should be written"
    assert read_json(state) == base, "state records what Nix wrote"

    # --- 2. an in-app edit persists across a re-run -----------------------
    cur = read_json(settings)
    cur["editor.fontSize"] = 18
    write_json(settings, cur)
    code, out = merge(user, b)
    assert code == 0, out
    assert read_json(settings)["editor.fontSize"] == 18, "in-app edit must persist"
    assert "override" in out and "editor.fontSize" in out, out

    # --- 3. baseline bump on an untouched key lands (state file works) ----
    reset(user)
    b1 = write_baseline(tmp, {"a": 1, "b": 2}, "b2.json")
    code, out = merge(user, b1)
    assert code == 0, out
    # the user never touches the file; Nix bumps b
    b2 = write_baseline(tmp, {"a": 1, "b": 3}, "b3.json")
    code, out = merge(user, b2)
    assert code == 0, out
    assert read_json(settings)["b"] == 3, "untouched key must take the new Nix value"
    assert read_json(settings)["a"] == 1
    assert read_json(state) == {"a": 1, "b": 3}, "state advances to the new baseline"

    # --- 4. baseline bump on a touched key keeps the user value -----------
    reset(user)
    b1 = write_baseline(tmp, {"k": 1}, "b4.json")
    merge(user, b1)
    cur = read_json(settings)
    cur["k"] = 99
    write_json(settings, cur)
    b2 = write_baseline(tmp, {"k": 2}, "b5.json")
    code, out = merge(user, b2)
    assert code == 0, out
    assert read_json(settings)["k"] == 99, "touched key keeps the user value"
    assert "override" in out and "k" in out, out

    # --- 5. JSONC (comments + trailing commas) loads without clobbering ---
    reset(user)
    jsonc = (
        "{\n"
        "  // a line comment\n"
        '  "editor.fontSize": 20,  /* a block comment */\n'
        '  "workbench.colorTheme": "Default Light",\n'
        '  "url.with.slash": "https://example.com//not-a-comment",\n'
        "}\n"
    )
    with open(settings, "w") as f:
        f.write(jsonc)
    # baseline adds a new key so a rewrite happens (comments are lost on rewrite)
    b = write_baseline(
        tmp,
        {
            "editor.fontSize": 14,
            "workbench.colorTheme": "Default Dark",
            "url.with.slash": "https://x",
            "new.key": "N",
        },
        "b6.json",
    )
    code, out = merge(user, b)
    assert code == 0, out
    result = read_json(settings)  # strict JSON now: proves comments were stripped
    assert result == {
        "editor.fontSize": 20,
        "workbench.colorTheme": "Default Light",
        "url.with.slash": "https://example.com//not-a-comment",
        "new.key": "N",
    }, result
    text = open(settings).read()
    assert "a line comment" not in text and "a block comment" not in text

    # --- 6. an unparseable live file aborts loudly and writes nothing -----
    reset(user)
    broken = "{ this is not valid json"
    with open(settings, "w") as f:
        f.write(broken)
    before = open(settings, "rb").read()
    b = write_baseline(tmp, {"editor.fontSize": 14}, "b7.json")
    code, out = merge(user, b)
    assert code != 0, "unparseable live file must abort"
    assert "cannot parse" in out, out
    assert open(settings, "rb").read() == before, "unparseable file must not be touched"
    assert not os.path.exists(state), "no state file on abort"

    # --- 6b. unterminated block comment is rejected -----------------------
    reset(user)
    with open(settings, "w") as f:
        f.write('{"x": 1} /* unfinished')
    before = open(settings, "rb").read()
    b = write_baseline(tmp, {"x": 1, "y": 2}, "b7b.json")
    code, out = merge(user, b)
    assert code != 0, "unterminated block comment must abort"
    assert "cannot parse" in out, out
    assert open(settings, "rb").read() == before, "file with unterminated comment must not be touched"
    assert not os.path.exists(state), "no state file on abort"

    # --- 6c. block comment preserves token boundaries ---------------------
    reset(user)
    # Without whitespace preservation, 1/* note */2 would become 12
    with open(settings, "w") as f:
        f.write('{"x": 1/* note */2}')
    b = write_baseline(tmp, {"x": 12}, "b7c.json")
    code, out = merge(user, b)
    assert code != 0, "comment removal must not concatenate adjacent JSON tokens"
    assert "cannot parse" in out, out

    # --- 7. a retired key is removed when unmodified ----------------------
    reset(user)
    b1 = write_baseline(tmp, {"keep": 1, "old": 2}, "b8.json")
    merge(user, b1)
    b2 = write_baseline(tmp, {"keep": 1}, "b9.json")  # Nix retires "old"
    code, out = merge(user, b2)
    assert code == 0, out
    result = read_json(settings)
    assert "old" not in result, "unmodified retired key removed"
    assert result["keep"] == 1

    # --- 7b. a retired key the user changed is kept -----------------------
    reset(user)
    b1 = write_baseline(tmp, {"old": 2}, "b10.json")
    merge(user, b1)
    cur = read_json(settings)
    cur["old"] = 5
    write_json(settings, cur)
    b2 = write_baseline(tmp, {}, "b11.json")  # Nix retires "old"
    code, out = merge(user, b2)
    assert code == 0, out
    assert read_json(settings)["old"] == 5, "modified retired key kept"
    assert "retired" in out, out

    # --- 8. --check reports overrides and writes nothing ------------------
    reset(user)
    b = write_baseline(tmp, {"k": 1}, "b12.json")
    merge(user, b)  # seed: creates both the settings file and the state
    cur = read_json(settings)
    cur["k"] = 7
    write_json(settings, cur)
    settings_before = open(settings, "rb").read()
    state_before = open(state, "rb").read()
    code, out = merge(user, b, "--check")
    assert code == 0, out
    assert "override" in out and "k" in out, out
    assert open(settings, "rb").read() == settings_before, "--check writes nothing to the file"
    assert open(state, "rb").read() == state_before, "--check writes nothing to the state"

print("ok")
