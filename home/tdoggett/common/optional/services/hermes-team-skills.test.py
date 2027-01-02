"""Tests the main profile's skills.external_dirs reach config.yaml in system mode.

Run from the repo root (offline; nix builds the defaults and the merge tool):
  python3 home/tdoggett/common/optional/services/hermes-team-skills.test.py

What it checks (against barliman, the system-mode host whose config.yaml is
written whole by the system service):
  1. the main profile's hermesDefaultConfig declares skills.external_dirs
     pointing at the shared team-skills library;
  2. a fresh config merged with pkgs.managed-config-merge gains that directory;
  3. a live-shaped config.yaml — the stale hand-edit
     skills.external_dirs pointing at an old, wrong path — with the stale key
     removed the way the documented hand-a-key-back-to-Nix procedure says,
     gains the same directory and no /home/tdoggett entry anywhere.

Why: the system service merges the defaults file only (the user-service
activation never runs), so the directory has to live in the defaults, or the
team skills silently drop out of config.yaml. extraSkillDirs stays for
user-mode hosts, where the HM activation does merge it.

Stdlib only: no pyyaml. The merged config.yaml is parsed with a small reader
for the skills section, the only section this test cares about.
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[5]
HOST = "barliman"
HM_USER = "tdoggett"
DEFAULTS_ATTR = (
    f".#nixosConfigurations.{HOST}.config.home-manager.users.{HM_USER}."
    "programs.hermes.defaultConfigFile"
)
SKILLS_DIR_ATTR = (
    f".#nixosConfigurations.{HOST}.config.home-manager.users.{HM_USER}."
    "services.hermes-build-team.skillsDir"
)
MERGE_ATTR = ".#packages.x86_64-linux.managed-config-merge"
TEAM_SKILLS_BASENAME = "/team-skills"
STALE_PATH = "/home/tdoggett/.hermes/team-skills"


def nix_eval(attr):
    return subprocess.check_output(
        ["nix", "eval", "--raw", attr], cwd=REPO_ROOT, text=True
    ).strip()


def build_defaults():
    out = subprocess.check_output(
        ["nix", "build", "--no-link", DEFAULTS_ATTR, "--print-out-paths"],
        cwd=REPO_ROOT,
        text=True,
    )
    return out.strip().splitlines()[-1]


def build_merge():
    out = subprocess.check_output(
        ["nix", "build", "--no-link", MERGE_ATTR, "--print-out-paths"],
        cwd=REPO_ROOT,
        text=True,
    )
    exe = Path(out.strip().splitlines()[-1]) / "bin" / "managed-config-merge"
    if not exe.exists():
        raise SystemExit(f"managed-config-merge not found at {exe}")
    return exe


def read_external_dirs(text):
    """Parse the `skills.external_dirs` list from merged config.yaml text."""
    dirs = []
    in_skills = False
    in_external_dirs = False
    for raw in text.splitlines():
        line = raw.rstrip("\n")
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not line.startswith((" ", "\t", "-")):
            in_skills = stripped.rstrip(":") == "skills"
            in_external_dirs = False
            continue
        if not in_skills:
            continue
        if stripped.startswith("external_dirs:"):
            in_external_dirs = True
            continue
        if in_external_dirs:
            if stripped.startswith("- "):
                dirs.append(stripped[2:].strip().strip("'\""))
                continue
            in_external_dirs = False
    return dirs


def merge(merge_exe, defaults_path, cfg_path):
    subprocess.check_call([str(merge_exe), "--defaults", defaults_path, str(cfg_path)])
    return cfg_path.read_text()


def main():
    defaults_path = build_defaults()
    skills_dir = nix_eval(SKILLS_DIR_ATTR)
    if not skills_dir.startswith("/") or not skills_dir.endswith(TEAM_SKILLS_BASENAME):
        raise SystemExit(f"FAIL: skillsDir is not an absolute team-skills path: {skills_dir!r}")

    with open(defaults_path) as f:
        defaults = json.load(f)
    declared = (defaults.get("skills") or {}).get("external_dirs") or []
    if skills_dir not in declared:
        raise SystemExit(
            "FAIL: hermesDefaultConfig does not declare the team-skills directory\n"
            f"  declared skills.external_dirs: {json.dumps(declared)}\n"
            f"  expected: {skills_dir}"
        )

    merge_exe = build_merge()

    # (a) fresh file, merged against the defaults.
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "config.yaml"
        merged_text = merge(merge_exe, defaults_path, cfg)
        dirs = read_external_dirs(merged_text)
        if skills_dir not in dirs:
            raise SystemExit(
                f"FAIL (fresh merge): skills.external_dirs {json.dumps(dirs)} "
                f"missing {skills_dir!r}"
            )

    # (b) the live hand-edit, key removed per the documented procedure.
    hand_edit = (
        "# live hand-edit (stale wrong path)\n"
        "skills:\n"
        "  external_dirs:\n"
        f"    - {STALE_PATH}\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "config.yaml"
        cfg.write_text(hand_edit)
        # Hand the stale key back to Nix: delete the skills section.
        lines = hand_edit.splitlines(keepends=True)
        drop = next(i for i, line in enumerate(lines) if line.startswith("skills:"))
        cfg.write_text("".join(lines[:drop]))
        merged_text = merge(merge_exe, defaults_path, cfg)
        dirs = read_external_dirs(merged_text)
        if skills_dir not in dirs:
            raise SystemExit(
                f"FAIL (stale key removed): skills.external_dirs {json.dumps(dirs)} "
                f"missing {skills_dir!r}"
            )
        if STALE_PATH in merged_text or "/home/tdoggett" in merged_text:
            raise SystemExit(
                "FAIL (stale key removed): merged config still names the stale "
                f"entry {STALE_PATH!r}"
            )

    print("OK: hermesDefaultConfig declares the team-skills directory", skills_dir)
    print("OK: fresh merge gains it; the stale hand-edit (removed) leaves no /home/tdoggett entry")


if __name__ == "__main__":
    sys.exit(main())
