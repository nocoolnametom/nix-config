#!/usr/bin/env python3
"""Test retry-repetition-cut.patch: a reply cut for a repetition loop is asked for again, and the run goes on.

Runs real agent turns against a local endpoint that plays the model. Offline, in a temporary HERMES_HOME.
Run it with the Python environment of the package to test (it must fail on one without the patch):

    env=$(nix build --no-link --print-out-paths \\
      .#nixosConfigurations.barliman.config.services.hermes-agent.package.hermesVenv)
    $env/bin/python3 pkgs/hermes-agent/retry-repetition-cut.test.py
"""

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = tempfile.TemporaryDirectory()
os.environ.update(HOME=HOME.name, HERMES_HOME=HOME.name, NO_PROXY="127.0.0.1")
for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
    os.environ.pop(name, None)

LOOP = "I should read the file again. Then I can decide. But first, the file. "
ANSWER = "The tea shop opens at nine."
TOOL = {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {
    "name": "todo", "arguments": json.dumps({"todos": [{"id": "1", "content": "Read the hours", "status": "pending"}]})}}]}


class Model:
    """Plays one reply per request, in order; the last one repeats."""

    def __init__(self, *replies):
        self.replies, self.requests, self.stop = replies, [], threading.Event()
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = json.dumps({"object": "list", "data": [
                    {"id": "fixture", "object": "model", "context_length": 131072}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model.requests.append(request)
                reply = model.replies[min(len(model.requests), len(model.replies)) - 1]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    if reply in ("reasoning_content", "content"):  # loop there until the client hangs up
                        while not model.stop.is_set():
                            self.chunk({reply: LOOP})
                    elif reply == "tool":
                        self.chunk(TOOL)
                        self.chunk({}, "tool_calls")
                    else:
                        self.chunk({"content": reply})
                        self.chunk({}, "stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def chunk(self, delta, finish_reason=None):
                self.wfile.write(b"data: " + json.dumps({
                    "id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 0, "model": "fixture",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}).encode() + b"\n\n")
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def turn(self):
        from run_agent import AIAgent

        agent = AIAgent(
            model="fixture", provider="custom", base_url=f"http://127.0.0.1:{self.server.server_port}/v1",
            api_key="fixture", api_mode="chat_completions", quiet_mode=True, skip_memory=True,
            skip_context_files=True, enabled_toolsets=["todo"], max_iterations=8)
        try:
            return agent.run_conversation("When does the tea shop open?")
        finally:
            self.stop.set()
            self.server.shutdown()
            self.server.server_close()


class RetryRepetitionCut(unittest.TestCase):
    def check_finished(self, model, requests):
        result = model.turn()
        self.assertTrue(result["completed"], result.get("error"))
        self.assertEqual(result["final_response"], ANSWER)
        self.assertEqual(len(model.requests), requests)
        self.assertNotIn(LOOP.strip(), json.dumps(result["messages"]))
        return result

    def test_run_goes_on_after_a_loop_in_the_reasoning(self):
        model = Model("tool", "reasoning_content", ANSWER)
        result = self.check_finished(model, 3)
        # Work done before the loop is kept, and the same conversation is sent again.
        self.assertIn("tool", [m["role"] for m in result["messages"]])
        self.assertEqual(model.requests[1]["messages"], model.requests[2]["messages"])

    def test_run_goes_on_after_a_loop_in_the_answer(self):
        self.check_finished(Model("content", ANSWER), 2)

    def test_each_reply_has_its_own_retries(self):
        loop = "reasoning_content"
        self.check_finished(Model(loop, loop, "tool", loop, loop, ANSWER), 6)

    def test_a_model_that_only_loops_still_ends_the_run(self):
        model = Model("reasoning_content")
        result = model.turn()
        self.assertFalse(result["completed"])
        self.assertIn("Repetition Detected", result["final_response"])
        self.assertEqual(len(model.requests), 3)


if __name__ == "__main__":
    unittest.main()
