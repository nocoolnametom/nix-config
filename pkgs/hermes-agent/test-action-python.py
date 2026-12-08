import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from hermes_cli import _launchers, web_server_gateway
from pm.nix_admission import nix_package


class ActionPythonTest(unittest.TestCase):
    def test_action_uses_nix_python_only_for_nix_installs(self):
        for is_nix in (True, False):
            for args in (["doctor"], ["-p", "worker", "security", "audit"]):
                with self.subTest(is_nix=is_nix, args=args), tempfile.TemporaryFile() as output:
                    with (
                        patch("pm.nix_admission.nix_package", return_value=object() if is_nix else None),
                        patch.object(_launchers, "resolve_store_python", return_value="/pm/python"),
                        patch.object(web_server_gateway, "_action_targets_system_gateway", return_value=False),
                        patch.object(web_server_gateway, "_profile_action_environment", return_value={}),
                        patch.object(subprocess, "Popen") as popen,
                    ):
                        web_server_gateway._spawn_hermes_action(args, "test", output=output)
                    command = popen.call_args.args[0]
                    self.assertEqual(command[0], sys.executable if is_nix else "/pm/python")
                    self.assertEqual(command[-len(args):], args)

    def test_nix_actions_start_without_a_pm_environment(self):
        self.assertIsNotNone(nix_package())
        cases = (
            (["doctor"], b"hermes doctor"),
            (["security", "audit", "--skip-venv", "--skip-plugins", "--skip-mcp"], b"no components discovered"),
        )
        for args, expected in cases:
            with self.subTest(args=args), tempfile.TemporaryFile() as output:
                with patch.object(_launchers, "resolve_store_python", return_value="/missing/pm/python"):
                    child = web_server_gateway._spawn_hermes_action(args, "test", output=output)
                    status = child.wait(timeout=90)
                self.assertIn(status, (0, 1) if args[0] == "doctor" else (0,))
                output.seek(0)
                result = output.read().lower()
                self.assertIn(expected, result)
                self.assertNotIn(b"no dependency environment is committed", result)
                self.assertNotIn(b"traceback (most recent call last)", result)
                if args[0] == "doctor":
                    self.assertRegex(result, rb"(found \d+ issue\(s\) to address|all checks passed)")


if __name__ == "__main__":
    unittest.main()
