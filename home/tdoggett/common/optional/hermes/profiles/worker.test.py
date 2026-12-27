"""Unit tests for the worker profile's per-model reasoning_effort resolution.

Run (offline; no network):
  python3 home/tdoggett/common/optional/hermes/profiles/worker.test.py

What it does:
  1. Builds the real worker config.yaml for barliman (nix build --no-link).
  2. Resolves the effective reasoning_effort for the worker's default model
     (bill's Qwen4) and for its Inkling fallback, using Hermes's documented
     precedence: session override (n/a here) > per-model override from
     agent.reasoning_overrides > global agent.reasoning_effort > "medium".
  3. Sends each resolved request to an in-process fake OpenAI server that
     rejects "medium" for the bill Qwen4 model (400) and accepts everything
     else. It asserts:
       - the Inkling fallback keeps Hermes's default level (medium)
       - the bill Qwen4 model gets "high" (anything but medium)

Why: bill's Qwen4-35B-A3B 400s on reasoning_effort=medium (supported: low,
high, xhigh). The worker config inherits the "medium" default, so the
per-model override is the only thing between the worker and a 400.

Note: localhost TCP is blocked in this sandbox, so the "server" is an
in-process stub, not a socket; the rejection logic is identical.
"""
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[6]
DEFAULT_HOST = "barliman"
INKLING_MODEL = "user.Inkling-2-Mini-GGUF-hermes"


def parse_config(path):
    """Minimal reader for the generated config.yaml (stdlib only).

    Reads only what the test needs: model.default, agent.reasoning_effort and
    the agent.reasoning_overrides map.
    """
    cfg = {"agent": {}, "model": {}}
    section = None
    nested_overrides = False
    overrides = {}
    for raw in open(path):
        line = raw.rstrip("\n")
        stripped = line.strip()
        if not stripped or stripped.startswith("%") or stripped == "---":
            continue
        if not line.startswith(" "):
            section = stripped.rstrip(":")
            nested_overrides = False
            continue
        if section == "model" and stripped.startswith("default:"):
            cfg["model"]["default"] = stripped.split(":", 1)[1].strip().strip("'\"")
            continue
        if section != "agent":
            continue
        if stripped.startswith("reasoning_overrides"):
            nested_overrides = True
            continue
        if nested_overrides and line.startswith("    ") and ":" in stripped:
            key, val = stripped.split(":", 1)
            overrides[key.strip()] = val.strip().strip("'\"")
            continue
        if stripped.startswith("reasoning_effort"):
            cfg["agent"]["reasoning_effort"] = stripped.split(":", 1)[1].strip().strip("'\"")
    cfg["agent"]["reasoning_overrides"] = overrides
    return cfg


def build_worker_config(host=DEFAULT_HOST):
    attr = (
        f".#nixosConfigurations.{host}.config.home-manager.users.tdoggett."
        'services.hermes-agent.hermesHomeFiles."profiles/worker/config.yaml"'
    )
    out = subprocess.check_output(
        ["nix", "build", "--no-link", attr, "--print-out-paths"],
        cwd=REPO_ROOT, text=True,
    ).strip().splitlines()
    return out[-1]


def resolve_effort(cfg, model):
    """Hermes's documented precedence for one model (docs: reasoning_effort).

    Session override (n/a in this static config) > per-model override >
    global agent.reasoning_effort > "medium".
    """
    agent = cfg.get("agent") or {}
    overrides = agent.get("reasoning_overrides") or {}
    for key, value in overrides.items():
        if model == key:
            return value
        # bare model name (no provider prefix) or provider-prefixed variant
        if model.rsplit(".", 1)[-1] == key or model.rsplit("/", 1)[-1] == key:
            return value
    return agent.get("reasoning_effort") or "medium"


def fake_openai(model, effort):
    """The rejection logic of the fake OpenAI server: medium is rejected for
    the bill Qwen4 model (supported: low, high, xhigh), accepted everywhere
    else."""
    allowed = {"low", "high", "xhigh"}
    if model.startswith("bill.Qwen4"):
        if effort not in allowed:
            return 400, {"error": {"message": "invalid reasoning_effort"}}
    # For other models, keep original behavior: reject medium only for Qwen4.
    if model.startswith("bill.Qwen4") and effort == "medium":
        return 400, {"error": {"message": "invalid reasoning_effort"}}
    return 200, {"ok": True, "reasoning_effort": effort}


def main():
    cfg_path = build_worker_config()
    print(f"worker config: {cfg_path}")
    cfg = parse_config(cfg_path)

    qwen = cfg["model"]["default"]
    assert qwen.startswith("bill.Qwen4"), f"worker default is not bill's Qwen4: {qwen}"
    inkling = INKLING_MODEL
    inkling_effort = resolve_effort(cfg, inkling)
    qwen_effort = resolve_effort(cfg, qwen)
    print(f"Inkling ({inkling}):         {inkling_effort}")
    print(f"Qwen4 ({qwen}):  {qwen_effort}")

    status, body = fake_openai(inkling, inkling_effort)
    assert status == 200, f"Inkling request failed: {status} {body}"
    status, body = fake_openai(qwen, qwen_effort)
    assert status == 200, f"Qwen4 request failed at {qwen_effort!r}: {status} {body}"

    # The regression half: the Qwen4 model must NOT keep the default level.
    assert qwen_effort != "medium", (
        "Qwen4 still resolves to medium, which bill's Qwen4 rejects (400): "
        "add agent.reasoning_overrides in the worker profile"
    )
    # The override must not leak to the fallback.
    assert inkling_effort == "medium", (
        f"Inkling fallback no longer medium: {inkling_effort!r}"
    )
    print("OK: Inkling keeps medium; Qwen4 resolves to", qwen_effort)


if __name__ == "__main__":
    sys.exit(main())
