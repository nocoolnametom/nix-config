"""Tests for lemonade-providers-refresh.sh, against a small fake Lemonade.

Run: nix shell nixpkgs#python3 nixpkgs#curl nixpkgs#jq -c \
       python3 hosts/common/optional/services/lemonade-providers-refresh.test.py
"""

import json
import os
import subprocess
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SCRIPT = Path(__file__).with_name("lemonade-providers-refresh.sh")
PROVIDERS = [
    {"name": "hill", "base_url": "http://hill.example/api/v1", "allow_insecure_http": True},
    {"name": "pond", "base_url": "http://pond.example/v1", "allow_insecure_http": True},
]


class Refresh(unittest.TestCase):
    def setUp(self):
        test = self
        self.models, self.found, self.installs, self.keys = [], 3, [], set()

        class Fake(BaseHTTPRequestHandler):
            def reply(self, code, body):
                self.send_response(code)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_GET(self):
                test.keys.add(self.headers["Authorization"])
                self.reply(200, {"data": [{"id": i} for i in test.models]})

            def do_POST(self):
                test.keys.add(self.headers["Authorization"])
                body = self.rfile.read(int(self.headers["Content-Length"]))
                test.installs.append((self.path, json.loads(body)))
                if test.found is None:
                    return self.reply(500, {"error": "no connection"})
                self.reply(200, {"models_discovered": test.found})

            def log_message(self, *_):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def run_script(self, url=None):
        # The options writeShellApplication sets.
        return subprocess.run(
            ["bash", "-euo", "pipefail", str(SCRIPT)],
            env={
                "PATH": os.environ["PATH"],
                "LEMONADE_URL": url or self.url,
                "LEMONADE_API_KEY": "example-key",
                "LEMONADE_PROVIDERS": json.dumps(PROVIDERS),
            },
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_asks_again_only_for_the_empty_provider(self):
        self.models = ["pond.small", "hillside-model", "user.hill.x"]
        run = self.run_script()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            self.installs,
            [
                (
                    "/v1/install",
                    {
                        "backend": "cloud",
                        "provider": "hill",
                        "base_url": "http://hill.example/api/v1",
                        "allow_insecure_http": True,
                    },
                )
            ],
        )
        self.assertEqual(self.keys, {"Bearer example-key"})
        self.assertIn("hill: no models were listed; found 3 now", run.stdout)

    def test_leaves_providers_with_models_alone(self):
        self.models = ["pond.small", "hill.big"]
        run = self.run_script()
        self.assertEqual((run.returncode, self.installs, run.stdout), (0, [], ""))

    def test_a_provider_still_away_is_no_failure_and_the_next_is_asked(self):
        self.found = None
        run = self.run_script()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual([b["provider"] for _, b in self.installs], ["hill", "pond"])
        self.assertIn("hill: no models were listed; found 0 now", run.stdout)

    def test_lemonade_down_is_no_failure(self):
        run = self.run_script("http://127.0.0.1:1")
        self.assertEqual((run.returncode, self.installs), (0, []), run.stderr)


if __name__ == "__main__":
    unittest.main()
