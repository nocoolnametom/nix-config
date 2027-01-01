"""Tests for build-team-supervisor's branch name correction.

Run with Hermes's Python (the worktree test is skipped without it):
$(nix build --no-link --print-out-paths .#nixosConfigurations.barliman.config.services.hermes-agent.package.hermesVenv)/bin/python3 test_build_team_supervisor.py
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

spec = importlib.util.spec_from_file_location(
    "build_team_supervisor", Path(__file__).resolve().parent / "__init__.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class ValidBranchTest(unittest.TestCase):
    def test_names(self):
        for name, want in {
            "tea/t_1-bump-tea-to-v1.1.": "tea/t_1-bump-tea-to-v1.1",
            "tea/t_1-wait...what": "tea/t_1-wait.what",
            "tea/t_1-update-flake.lock": "tea/t_1-update-flake",
            "tea/t_1-odd-.": "tea/t_1-odd",
            "tea/t_1-bump-to-v1.1.2": "tea/t_1-bump-to-v1.1.2",
            "wt/t_1": "wt/t_1",
        }.items():
            self.assertEqual(mod._valid_branch(name), want)


class WorktreeTest(unittest.TestCase):
    def test_card_with_a_version_in_its_title_gets_a_worktree(self):
        try:
            from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
            from hermes_cli import kanban_db_workspace as kbw, projects_db
        except Exception as exc:
            self.skipTest(f"Hermes not importable: {exc}")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
                os.environ, {"HERMES_HOME": f"{tmp}/home", "HOME": tmp}):
            os.environ.pop("HERMES_KANBAN_TASK", None)
            repo = f"{tmp}/tea-shop"
            subprocess.run(["git", "init", "-q", repo], check=True)
            subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.com",
                            "commit", "-q", "--allow-empty", "-m", "start"], check=True)
            with projects_db.connect_closing() as conn:
                projects_db.create_project(conn, name="Tea Shop", slug="tea-shop", folders=[repo])
            with kbc.connect_closing() as conn:
                card = kb.get_task(conn, kb.create_task(
                    conn, title="Implement: bump hermes-agent pin to v1.1.2",
                    assignee="worker", project_id="tea-shop"))
            self.assertTrue(card.branch_name.endswith("."), "upstream fixed it: drop the correction")
            with self.assertRaises(Exception):
                kbw._resolve_worktree_workspace(card)
            self.assertTrue(mod._fix_branch_names())
            path, branch = kbw._resolve_worktree_workspace(card)
            self.assertTrue(path.is_dir())
            self.assertFalse(branch.endswith("."))


if __name__ == "__main__":
    unittest.main(verbosity=2)
