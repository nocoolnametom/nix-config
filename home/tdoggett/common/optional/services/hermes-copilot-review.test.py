#!/usr/bin/env python3
"""Tests for hermes-copilot-review.sh, with a fake curl that plays GitHub.

Run from the repo root:
    nix shell nixpkgs#python3 nixpkgs#jq nixpkgs#bash nixpkgs#coreutils -c \
        python3 home/tdoggett/common/optional/services/hermes-copilot-review.test.py

Offline: temp dirs only; sleep is faked so it runs instantly.
"""

import os
import pathlib
import subprocess
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).with_name("hermes-copilot-review.sh")

# The fake curl logs its arguments and answers by URL:
#   .../requested_reviewers  -> $FAKE_POST_STATUS (ok|fail)
#   .../timeline             -> $FAKE_TIMELINE file contents
FAKE_CURL = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >>"$FAKE_LOG"
url=${@: -1}
case $url in
  */requested_reviewers)
    if [ "$FAKE_POST_STATUS" = ok ]; then
      echo '{"requested_reviewers": [], "requested_teams": []}'
    else
      echo '{"message": "Resource not accessible by personal access token"}'; exit 22
    fi ;;
  */timeline*) cat "$FAKE_TIMELINE" ;;
  *) exit 22 ;;
esac
"""

COPILOT_REQUESTED = '[{"event":"committed"},{"event":"review_requested","requested_reviewer":{"login":"Copilot"}}]'
NOTHING = '[{"event":"committed"}]'


class CopilotReview(unittest.TestCase):
    def run_script(self, post="ok", timeline=COPILOT_REQUESTED, token="tok123"):
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            bin_ = d / "bin"
            bin_.mkdir()
            (bin_ / "curl").write_text(FAKE_CURL)
            (bin_ / "sleep").write_text("#!/usr/bin/env bash\n")
            for f in bin_.iterdir():
                f.chmod(0o755)
            token_file = d / "token"
            if token is not None:
                token_file.write_text(token)
            (d / "timeline").write_text(timeline)
            env = dict(
                os.environ,
                PATH=f"{bin_}:{os.environ['PATH']}",
                FAKE_LOG=str(d / "log"),
                FAKE_POST_STATUS=post,
                FAKE_TIMELINE=str(d / "timeline"),
            )
            r = subprocess.run(
                ["bash", "-euo", "pipefail", str(SCRIPT), str(token_file), "owner/repo", "42"],
                env=env, capture_output=True, text=True,
            )
            log = (d / "log").read_text() if (d / "log").exists() else ""
            return r, log

    def test_confirmed_by_timeline_although_reviewer_list_is_empty(self):
        r, log = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "Copilot review requested.")
        self.assertIn("copilot-pull-request-reviewer[bot]", log)
        self.assertIn("repos/owner/repo/pulls/42/requested_reviewers", log)
        self.assertIn("Authorization: Bearer tok123", log)

    def test_accepted_but_never_on_timeline_is_reported(self):
        r, _ = self.run_script(timeline=NOTHING)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("not confirmed", r.stdout)

    def test_refused_request_never_fails(self):
        r, _ = self.run_script(post="fail")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("GitHub refused (Resource not accessible", r.stdout)

    def test_missing_token_never_fails_and_calls_nothing(self):
        r, log = self.run_script(token=None)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("no token", r.stdout)
        self.assertEqual(log, "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
