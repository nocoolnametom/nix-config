#!/usr/bin/env python3
"""Tests for hermes-pr-watch (hermes-git-publish.nix): it creates cards, but never starts one.

Starting cards is hermes-board-advance's job, because it is what honours
hermes-board-pause. On 2026-12-28 hermes-pr-watch dispatched a merged pull
request's retro card itself, in the middle of a pause.

Run, from the repository's root:
  nix eval --raw .#nixosConfigurations.barliman.config.home-manager.users.tdoggett.services.hermes-git-publish.prWatch.package.text > /tmp/pr-watch.sh
  nix shell nixpkgs#python3 nixpkgs#bash nixpkgs#jq nixpkgs#coreutils -c python3 -I home/tdoggett/common/optional/services/hermes-pr-watch.test.py /tmp/pr-watch.sh

Offline: the script's PATH line and its token helper are replaced, `hermes`
and `curl` are fakes, and its state is in a temporary directory.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(sys.argv.pop(1)).read_text()

FAKE_HERMES = r"""#!/usr/bin/env bash
echo "$*" >>"$CALLS"
case "$1 $2" in
"kanban list") echo '[]' ;;
"kanban show") echo '{"runs": []}' ;;
"kanban create")
	cat >/dev/null
	echo '{"id": "t_new"}'
	;;
esac
"""
FAKE_CURL = """#!/usr/bin/env bash
echo '{"state": "closed", "merged": true, "closed_at": "2026-01-01T00:00:00Z"}'
"""


def run_watch():
    """One pass over one merged pull request; returns (process, hermes calls, record closed)."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        fakes = tmp / "bin"
        fakes.mkdir()
        for name, text in {"hermes": FAKE_HERMES, "curl": FAKE_CURL, "token": "#!/usr/bin/env bash\necho fake\n"}.items():
            (fakes / name).write_text(text)
            (fakes / name).chmod(0o755)
        script = re.sub(r"^export PATH=.*$", "", SCRIPT, flags=re.M)
        script, tokens = re.subn(r"/nix/store/\S*/bin/github-app-token", str(fakes / "token"), script)
        assert tokens, "the token helper is not where this test expects it"
        (tmp / "watch.sh").write_text(script)
        prs = tmp / "state/hermes-git-publish/prs"
        prs.mkdir(parents=True)
        record = {"repo": "owner/repo", "number": 1, "url": "https://example.invalid/1", "card": "t_old", "pushed": 0}
        (prs / "repo__1.json").write_text(json.dumps(record))
        calls = tmp / "calls"
        calls.touch()
        run = subprocess.run(
            ["bash", str(tmp / "watch.sh")],
            env={
                "PATH": f"{fakes}:{os.environ['PATH']}",
                "HOME": str(tmp),
                "XDG_STATE_HOME": str(tmp / "state"),
                "CALLS": str(calls),
            },
            capture_output=True,
            text=True,
        )
        return run, calls.read_text().splitlines(), (prs / "closed/repo__1.json").exists()


class PrWatch(unittest.TestCase):
    def test_merged_pr_gets_a_card_that_is_not_started(self):
        run, calls, closed = run_watch()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(closed)
        self.assertEqual(len([c for c in calls if c.startswith("kanban create Retro:")]), 1, calls)
        self.assertEqual([c for c in calls if "dispatch" in c], [])


if __name__ == "__main__":
    unittest.main()
