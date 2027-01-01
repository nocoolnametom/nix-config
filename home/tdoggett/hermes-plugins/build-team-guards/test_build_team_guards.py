"""Tests for the build-team-guards "completion needs proof" rule.

Each case calls the real pre_tool_call hook with a fake kanban_complete and
checks whether it is refused. The card title is injected per test, so no board
is needed. Run with `python3 -m unittest` from this directory, or
`python3 test_build_team_guards.py`.
"""
from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# The guard only engages inside a dispatched card (HERMES_KANBAN_TASK set).
os.environ["HERMES_KANBAN_TASK"] = "t_fake"

_PLUGIN = Path(__file__).resolve().parent / "__init__.py"
spec = importlib.util.spec_from_file_location("build_team_guards", _PLUGIN)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def _refuse(title: str, summary: str = "", result: str = ""):
    """Inject the card title, call the real pre_tool_call, return its result."""
    real = mod._task_title
    mod._task_title = lambda _task: title
    try:
        return mod._on_pre_tool_call(
            "kanban_complete",
            {"summary": summary, "result": result},
        )
    finally:
        mod._task_title = real


class CardClassTest(unittest.TestCase):
    def test_class_by_title(self):
        self.assertEqual(mod._card_class("Code: fix the parser"), "code")
        self.assertEqual(mod._card_class("Deploy: nginx on bombadil"), "deploy")
        self.assertEqual(mod._card_class("Integration: assemble"), "integration")
        self.assertEqual(mod._card_class("Integrate: manga-ingest"), "integration")
        self.assertEqual(mod._card_class("Integrate: manga-ingest (round 2)"), "integration")
        self.assertEqual(mod._card_class("Docs: write the guide"), "")
        self.assertEqual(mod._card_class("Build: something"), "")
        self.assertEqual(mod._card_class(""), "")


class CodeCardTest(unittest.TestCase):
    def test_refused_with_summary_only(self):
        out = _refuse("Code: add a feature", summary="Implemented X, looks good.")
        self.assertIsNotNone(out, "a code card with no evidence must be refused")
        self.assertEqual(out["action"], "block")
        self.assertIn("check-fast", out["message"])

    def test_allowed_with_check_fast_output(self):
        out = _refuse(
            "Code: add a feature",
            summary="Implemented X. make check-fast passed (exit 0).",
        )
        self.assertIsNone(out, "a code card naming check-fast must pass")

    def test_allowed_with_pass_line(self):
        out = _refuse("Code: fix", summary="tests/run.sh: PASS 1 parse; PASS 2 edge.")
        self.assertIsNone(out)

    def test_refused_with_deploy_proof(self):
        # A deploy-class marker is not code proof.
        out = _refuse("Code: add a feature", summary="Remote readback recorded.")
        self.assertIsNotNone(out, "code must not accept deploy-class proof")


class DeployCardTest(unittest.TestCase):
    def test_refused_with_summary_only(self):
        out = _refuse("Deploy: enable caddy", summary="Deployed and restarted the unit.")
        self.assertIsNotNone(out)
        self.assertIn("ssh", out["message"])

    def test_allowed_with_readback(self):
        out = _refuse(
            "Deploy: enable caddy",
            summary="Readback on bombadil: active (running) since 14:30.",
        )
        self.assertIsNone(out)

    def test_allowed_with_ssh(self):
        out = _refuse("Deploy: caddy", result="$ ssh bombadil systemctl status caddy")
        self.assertIsNone(out)

    def test_refused_with_code_proof(self):
        # A code-class marker is not deploy proof.
        out = _refuse("Deploy: enable caddy", summary="make check-fast passed (exit 0).")
        self.assertIsNotNone(out, "deploy must not accept code-class proof")


class IntegrationCardTest(unittest.TestCase):
    def test_refused_with_summary_only(self):
        out = _refuse("Integration: assemble", summary="Wired the parts together.")
        self.assertIsNotNone(out)

    def test_refused_with_test_run_only(self):
        # A test run alone is not enough: the assembly notes are required too.
        out = _refuse("Integrate: manga-ingest", summary="make check-fast passed.")
        self.assertIsNotNone(out, "a test run without assembly notes must be refused")

    def test_refused_with_assembly_only(self):
        # Assembly notes alone are not enough: the full test run is required too.
        out = _refuse("Integration: assemble", summary="Assembly complete.")
        self.assertIsNotNone(out, "assembly notes without a test run must be refused")

    def test_allowed_with_test_run_and_assembly(self):
        out = _refuse(
            "Integrate: manga-ingest",
            summary="make check-fast passed; assembly notes: two seam fixes.",
        )
        self.assertIsNone(out)


class FollowUpClassesTest(unittest.TestCase):
    def test_docs_not_refused(self):
        out = _refuse("Docs: write the guide", summary="Wrote the guide, rendered fine.")
        self.assertIsNone(out, "docs is a follow-up; must not be refused yet")

    def test_unknown_type_not_refused(self):
        out = _refuse("Build: a thing", summary="Done.")
        self.assertIsNone(out)

    def test_no_task_env_passes(self):
        saved = os.environ.pop("HERMES_KANBAN_TASK", None)
        try:
            out = mod._on_pre_tool_call("kanban_complete", {"summary": "x"})
        finally:
            if saved is not None:
                os.environ["HERMES_KANBAN_TASK"] = saved
        self.assertIsNone(out)


class CompleteMetadataSchemaTest(unittest.TestCase):
    """kanban_complete's metadata must stay free-form after Hermes sanitizes it.

    Needs Hermes's source on PYTHONPATH (skipped otherwise), e.g.
    PYTHONPATH=<hermes-agent source> python3 test_build_team_guards.py"""

    def test_sanitized_metadata_allows_keys(self):
        try:
            from tools.kanban_tools_schemas import KANBAN_COMPLETE_SCHEMA
            from tools.schema_sanitizer import sanitize_tool_schemas
        except Exception as exc:
            self.skipTest(f"Hermes source not importable: {exc}")
        class _Ctx:  # register() only adds hooks to it
            def register_hook(self, *_args):
                pass

        mod.register(_Ctx())
        tool = {"type": "function", "function": KANBAN_COMPLETE_SCHEMA}
        meta = sanitize_tool_schemas([tool])[0]["function"]["parameters"]["properties"]["metadata"]
        self.assertIs(meta.get("additionalProperties"), True, meta)


class SupersededCardsTest(unittest.TestCase):
    """A triage decision closes the cards that triage created by mistake.

    Needs Hermes's Python (skipped otherwise), e.g.
    $(nix build --no-link --print-out-paths .#nixosConfigurations.barliman.config.services.hermes-agent.package.hermesVenv)/bin/python3"""

    def setUp(self):
        try:
            from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
        except Exception as exc:
            self.skipTest(f"Hermes not importable: {exc}")
        self.kb, self.kbc = kb, kbc
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = mock.patch.dict(os.environ, {"HERMES_HOME": home.name, "HOME": home.name})
        env.start()
        self.addCleanup(env.stop)
        # An agent's own card in the environment would limit what may change.
        os.environ.pop("HERMES_KANBAN_TASK", None)
        with kbc.connect_closing() as conn:
            make = lambda title, **kw: kb.create_task(conn, title=title, assignee="worker", **kw)
            self.stuck = make("Implement: tea shop", initial_status="blocked")
            self.triage = make("Triage: tea shop", idempotency_key=f"triage:{self.stuck}:1")
            self.mistake = make("Implement: wrong folder", creator_task_id=self.triage)
            self.good = make("Implement: right folder", creator_task_id=self.triage)
            self.other = make("Implement: someone else's")

    def status(self, card):
        with self.kbc.connect_closing() as conn:
            return self.kb.get_task(conn, card).status

    def decide(self, **extra):
        return mod._apply_triage(self.triage, {"action": "replace", "cards": [self.good], **extra})

    def test_archives_its_own_mistake(self):
        self.decide(superseded=[self.mistake])
        self.assertEqual(self.status(self.mistake), "archived")
        self.assertEqual(self.status(self.stuck), "done")
        self.assertEqual(self.status(self.good), "ready")

    def test_works_when_the_stuck_card_is_already_closed(self):
        with self.kbc.connect_closing() as conn:
            self.kb.archive_task(conn, self.stuck)
        self.decide(superseded=[self.mistake])
        self.assertEqual(self.status(self.mistake), "archived")

    def test_leaves_other_cards_alone(self):
        self.decide(superseded=[self.other, self.good, "t_missing"])
        self.assertEqual(self.status(self.other), "ready")
        self.assertEqual(self.status(self.good), "ready")
        self.assertEqual(self.status(self.stuck), "done")


if __name__ == "__main__":
    unittest.main(verbosity=2)
