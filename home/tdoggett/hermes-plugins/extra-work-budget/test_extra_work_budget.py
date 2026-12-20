#!/usr/bin/env python3
"""Tests for extra-work-budget's remote-command guard (no Hermes needed).

Run: python3 -I home/tdoggett/hermes-plugins/extra-work-budget/test_extra_work_budget.py
"""

import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("ewb", Path(__file__).with_name("__init__.py"))
ewb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ewb)


def run(command, session):
    return ewb._on_pre_tool_call("terminal", {"command": command}, session_id=session)


def deploy(host, session, ok=True):
    result = json.dumps({"result": "Pushed"} if ok else {"error": "refused"})
    ewb._on_transform_tool_result("git_test_deploy", {"host": host}, result, session_id=session)


class SpentBudget(unittest.TestCase):
    """A worker whose budget is used up must still be able to hand off the card:
    on 2026-12-18 run 727 of t_b80b0f25 had kanban_block refused, so its report
    never reached the board and the run was recorded as a crash."""

    def setUp(self):
        ewb._sessions.clear()
        state = ewb._state("s")
        ewb._start_budget(state, "fallback", 1)
        state["used"] = 1

    def test_board_handoff_allowed(self):
        for tool in ("kanban_block", "kanban_complete", "kanban_comment"):
            self.assertIsNone(ewb._on_pre_tool_call(tool, {}, session_id="s"), tool)

    def test_other_tools_still_refused(self):
        self.assertEqual(run("nix eval .#foo", "s")["action"], "block")


class NoSameCardReview(unittest.TestCase):
    """On 2026-12-19 three worker cards called kanban_request_review and sat in
    `review` with no reviewer, blocking their chains' Review cards."""

    def setUp(self):
        ewb._sessions.clear()

    def test_refused_in_every_phase(self):
        out = ewb._on_pre_tool_call("kanban_request_review", {"summary": "x"}, session_id="s")
        self.assertEqual(out["action"], "block")
        self.assertIn("kanban_complete", out["message"])
        state = ewb._state("s")
        ewb._start_budget(state, "fallback", 1)
        state["used"] = 1
        self.assertEqual(ewb._on_pre_tool_call("kanban_request_review", {}, session_id="s")["action"], "block")

    def test_complete_still_allowed(self):
        self.assertIsNone(ewb._on_pre_tool_call("kanban_complete", {"summary": "x"}, session_id="s"))


class NoTimeRequests(unittest.TestCase):
    """t_19832ae3 (2026-12-19) blocked twice asking for "additional time"."""

    def setUp(self):
        ewb._sessions.clear()

    def block(self, reason):
        return ewb._on_pre_tool_call("kanban_block", {"reason": reason}, session_id="s")

    def test_time_request_refused(self):
        for reason in (
            "Need additional time to implement and verify multiple complex fixes",
            "Requesting more time for the checks.",
            "Extra Time needed",
        ):
            out = self.block(reason)
            self.assertEqual(out["action"], "block", reason)
            self.assertIn("Keep working", out["message"])

    def test_split_or_prioritise_request_refused(self):
        # t_633bc9cd's four blocks on 2026-12-19, reworded each time.
        for reason in (
            "This exceeds the current execution limits. Requesting a split of the work into smaller incremental tasks.",
            "Implementing all changes exceeds current execution limits. I need guidance on prioritization or splitting the work into smaller tasks.",
            "Need clarification on priority: the review comments cannot all be implemented. Please specify which subset should be addressed first or split the work into smaller tasks.",
            "Too many extensive review comments, exceeding current execution limits. Need task split or prioritization of specific comments.",
        ):
            out = self.block(reason)
            self.assertEqual(out["action"], "block", reason)
            self.assertIn("no execution limit", out["message"])

    def test_real_question_allowed(self):
        self.assertIsNone(self.block("The PR asks for a secret value; which sops key should hold it?"))
        self.assertIsNone(self.block("Timeout: nix eval exceeded the time limit on bill"))
        self.assertIsNone(self.block("Comment 4989238099 asks for absolute paths, comment 4989238138 for relative ones; which wins?"))


class PullRequestCardMustPublish(unittest.TestCase):
    """2026-12-19: t_a81c63f0 (PR #31's conflicts) completed with "committed and
    published to PR #31"; the merge was half-done and nothing was pushed."""

    def setUp(self):
        ewb._sessions.clear()

    def complete(self):
        return ewb._on_pre_tool_call("kanban_complete", {"summary": "done"}, session_id="h")

    def test_merge_card_must_publish(self):
        task("Merge conflicts: nocoolnametom/nix-config#31 (round 1)")
        # The merge stops on a conflict (exit 1) and is never finished.
        tool("terminal", {"command": "git -C /w merge origin/main"}, result=json.dumps({"output": "CONFLICT", "exit_code": 1}))
        out = self.complete()
        self.assertEqual(out["action"], "block")
        self.assertIn("git_publish", out["message"])

    def test_merge_card_with_nothing_published_refused(self):
        task("Merge conflicts + review comments: nocoolnametom/nix-config#31 (round 2)")
        self.assertEqual(self.complete()["action"], "block")

    def test_publish_then_complete_allowed(self):
        task("Merge conflicts: nocoolnametom/nix-config#35 (round 1)")
        tool("terminal", {"command": "git merge origin/main"})
        tool("terminal", {"command": "git commit --no-edit"})
        tool("git_publish", {"branch": "b"})
        self.assertIsNone(self.complete())

    def test_edit_after_publish_refused(self):
        task("Review follow-up: nocoolnametom/nix-config#40 (round 1)")
        tool("git_publish", {"branch": "b"})
        tool("patch", {"path": "/w/x.py"})
        self.assertEqual(self.complete()["action"], "block")

    def test_failed_publish_does_not_count(self):
        task("Review follow-up: nocoolnametom/nix-config#40 (round 1)")
        tool("patch", {"path": "/w/x.py"})
        tool("git_publish", {"branch": "b"}, result=json.dumps({"error": "git_publish refused: a test fails"}))
        self.assertEqual(self.complete()["action"], "block")

    def test_nothing_new_to_publish_counts_as_published(self):
        task("Review follow-up: nocoolnametom/nix-config#40 (round 1)")
        tool("terminal", {"command": "git reset --hard 0db0a692"})
        tool("git_publish", {"branch": "b"}, result=json.dumps({"error": "git_publish refused: nothing new to publish: 'b' is already at 0db0a692"}))
        self.assertIsNone(self.complete())

    def test_follow_up_answering_without_changes_allowed(self):
        task("Review follow-up: nocoolnametom/nix-config#33 (round 2)")
        tool("read_file", {"path": "/w/x.py"})
        self.assertIsNone(self.complete())

    def test_other_cards_untouched(self):
        task("Implement: something")
        tool("patch", {"path": "/w/x.py"})
        self.assertIsNone(self.complete())


class ClosedCard(unittest.TestCase):
    """After kanban_complete the run should stop: on 2026-12-18 t_3869ffab's
    worker completed, then called fix_done, got 25 more calls and spent 10+
    minutes writing a report nobody reads while holding an Inkling slot."""

    def setUp(self):
        ewb._sessions.clear()

    def close(self, ok=True):
        result = json.dumps({"ok": True} if ok else {"error": "refused"})
        return ewb._on_transform_tool_result("kanban_complete", {}, result, session_id="s")

    def test_complete_closes_the_run(self):
        self.assertIn("Reply with one line", self.close())
        self.assertEqual(run("git status", "s")["action"], "block")
        self.assertEqual(ewb._on_pre_tool_call("read_file", {"path": "x"}, session_id="s")["action"], "block")
        self.assertIn("closed", json.loads(ewb._handle_fix_done({}, session_id="s"))["result"])

    def test_board_calls_still_allowed_after_close(self):
        self.close()
        self.assertIsNone(ewb._on_pre_tool_call("kanban_comment", {}, session_id="s"))

    def test_failed_complete_does_not_close(self):
        self.close(ok=False)
        self.assertIsNone(run("git status", "s"))


class RemoteGuard(unittest.TestCase):
    def setUp(self):
        os.environ.pop("AGENT_WORKER_TEST_TARGETS", None)
        ewb._sessions.clear()

    def test_ssh_refused_without_deploy(self):
        self.assertEqual(run("ssh smeagol journalctl -u comin", "s")["action"], "block")

    def test_ssh_to_deployed_host_allowed(self):
        deploy("smeagol", "s")
        self.assertIsNone(run("ssh smeagol 'journalctl -u comin --since -30min'", "s"))
        self.assertIsNone(run("sleep 60 && ssh -o BatchMode=yes agent@smeagol comin status", "s"))

    def test_failed_deploy_grants_nothing(self):
        deploy("smeagol", "s", ok=False)
        self.assertEqual(run("ssh smeagol true", "s")["action"], "block")

    def test_other_host_refused(self):
        deploy("smeagol", "s")
        self.assertEqual(run("ssh feanor true", "s")["action"], "block")
        self.assertEqual(run("ssh smeagol true; ssh feanor true", "s")["action"], "block")

    def test_jump_and_proxy_refused(self):
        deploy("smeagol", "s")
        self.assertEqual(run("ssh -J feanor smeagol true", "s")["action"], "block")
        self.assertEqual(run("ssh -o ProxyCommand=nc smeagol true", "s")["action"], "block")

    def test_other_remote_tools_still_refused(self):
        deploy("smeagol", "s")
        self.assertEqual(run("ssh smeagol true && curl http://example", "s")["action"], "block")
        self.assertEqual(run("scp x smeagol:/tmp", "s")["action"], "block")

    def test_grant_is_per_session(self):
        deploy("smeagol", "a")
        self.assertEqual(run("ssh smeagol true", "b")["action"], "block")

    def test_local_commands_untouched(self):
        self.assertIsNone(run("ssh-keygen -l -f key.pub", "s"))


OK = json.dumps({"output": "", "exit_code": 0})


def tool(name, args, session="h", result=OK):
    """One call through both hooks, as Hermes makes it; returns the result text."""
    ewb._on_pre_tool_call(name, args, session_id=session)
    out = ewb._on_transform_tool_result(name, args, result, session_id=session)
    return out if out is not None else result


def task(title, session="h"):
    ewb._on_pre_llm_call(session_id=session, user_message=f"# Kanban task t_1: {title}\n\nBody")


class CommitReminder(unittest.TestCase):
    """2026-12-19: t_98629718 and t_fba0d811 ignored the SOUL's commit-at-every-
    milestone rule and sat on 5 files / ~1700 lines uncommitted for over an
    hour, after one of them had already lost a run to a crash."""

    def setUp(self):
        ewb._sessions.clear()
        task("Implement: something")

    def write(self, i):
        return tool("patch", {"path": f"f{i}.py"})

    def test_reminds_after_ten_writes_without_a_commit(self):
        notes = [self.write(i) for i in range(1, 11)]
        self.assertNotIn("[commit reminder]", "".join(notes[:9]))
        self.assertIn("[commit reminder] 10 file writes", notes[9])

    def test_a_commit_resets_the_count(self):
        for i in range(9):
            self.write(i)
        tool("terminal", {"command": "git -C /w commit -am 'wip: x'"})
        self.assertNotIn("[commit reminder]", self.write(10))

    def test_a_failed_commit_does_not_reset(self):
        for i in range(9):
            self.write(i)
        tool("terminal", {"command": "git commit -am x"}, result=json.dumps({"output": "hook failed", "exit_code": 1}))
        self.assertIn("[commit reminder]", self.write(10))

    def test_shell_writes_count(self):
        for cmd in ("sed -i 's/a/b/' f.nix", "cat > f.sh <<'EOF'\nx\nEOF", "python3 - <<'EOF'\nPath('f').write_text('x')\nEOF",
                    "echo x >> notes.md", "git apply fix.patch", "printf x | tee out.txt"):
            self.assertTrue(ewb._is_write("terminal", {"command": cmd}), cmd)

    def test_reads_and_scratch_redirects_dont_count(self):
        for cmd in ("grep -rn foo . 2>&1 | head", "nix build .#x > /dev/null", "make check-eval > /tmp/eval.log 2>&1",
                    "git diff --stat", "cat flake.nix", "[ $a -gt 1 ] && echo y"):
            self.assertFalse(ewb._is_write("terminal", {"command": cmd}), cmd)


class ReadingReminder(unittest.TestCase):
    """2026-12-19: t_fba0d811 read for 60 + 25 minutes without changing a file,
    though its SOUL says to start writing once it can name the change."""

    def setUp(self):
        ewb._sessions.clear()

    def reads(self, n):
        return [tool("read_file", {"path": f"f{i}"}) for i in range(n)]

    def test_writing_card_reminded_at_the_limit_then_every_fifteen(self):
        task("Implement: something")
        notes = self.reads(45)
        hits = [i + 1 for i, n in enumerate(notes) if "[reading budget]" in n]
        self.assertEqual(hits, [30, 45])
        # kanban_comment without task_id fails in a worker session (t_18de1297, 11:03).
        self.assertIn("task_id t_1)", notes[29])

    def test_no_reminder_once_a_file_was_written(self):
        task("Follow-up: something")
        self.reads(5)
        tool("write_file", {"path": "x"})
        self.assertFalse(any("[reading budget]" in n for n in self.reads(40)))

    def test_review_cards_are_left_alone(self):
        for title in ("Review: something", "Test and PR: something"):
            ewb._sessions.clear()
            task(title)
            self.assertFalse(any("[reading budget]" in n for n in self.reads(40)), title)


if __name__ == "__main__":
    sys.exit(unittest.main())
