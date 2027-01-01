"""Offline tests for model_trial.py, with fake `hf`, `lemond` and `hermes`.

Run: nix shell nixpkgs#python3 nixpkgs#bubblewrap nixpkgs#bash nixpkgs#util-linux -c python3 pkgs/model-trial/model_trial.test.py
"""

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("model_trial", HERE / "model_trial.py")
mt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mt)
mt.log = lambda message: None
mt.PORT = 18000 + os.getpid() % 900

# Starts "engines" as told by its user_models.json, like the real one.
LEMOND = f"""#!{sys.executable}
import json, os, pathlib, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer
conf = pathlib.Path(os.environ["XDG_CONFIG_HOME"], "lemonade")
model = json.loads((conf / "user_models.json").read_text())["trial"]
hub = pathlib.Path(json.loads((conf / "config.json").read_text())["models_dir"])
command = ["engine"]
for kind, checkpoint in model["checkpoints"].items():
    repo, file = checkpoint.split(":")
    cache = hub / ("models--" + repo.replace("/", "--"))
    command += [kind, (cache / "snapshots" / (cache / "refs/main").read_text() / file).read_text()]
args = model["recipe_options"][model["recipe"] + "_args"].split()
if os.environ.get("FAKE_ENGINE") != "ignores-lora":
    command += args
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def answer(self, body, code=200):
        self.send_response(code); self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        self.answer(json.dumps({{"all_models_loaded": [{{"launch_command": command}}]}}).encode())
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/v1/load":
            if os.environ.get("FAKE_ENGINE") == "refuses-lora" and "--lora" in args:
                return self.answer(b"adapter does not fit", 500)
            return self.answer(b"{{}}")
        self.send_response(200); self.end_headers()
        for i in range(3):
            time.sleep(0.01)
            delta = {{"choices": [{{"delta": {{"reasoning_content" if i < 2 else "content": "x"}}}}]}}
            self.wfile.write(b"data: " + json.dumps(delta).encode() + b"\\n\\n"); self.wfile.flush()
        self.wfile.write(b'data: {{"choices": [], "usage": {{"prompt_tokens": 8000, "completion_tokens": 256}}}}\\n\\ndata: [DONE]\\n\\n')
HTTPServer(("127.0.0.1", int(sys.argv[sys.argv.index("--port") + 1])), H).serve_forever()
"""

# Solves the tasks its SOLVE variable names, in the task's folder.
HERMES = r"""#!/usr/bin/env bash
[ -z "$(ls "$HERMES_HOME" | grep -v config.yaml)" ] || exit 9  # must be a fresh home
setsid --fork sleep 303 # like the real one's gateway: its own session, outlives the command
case "$FAKE_HERMES" in
broken) exit 1 ;;
endless) mkdir "$HERMES_HOME/logs"; echo "x INFO Turn ended: reason=max_iterations_reached(40/40) model=m" >"$HERMES_HOME/logs/agent.log"; exit 1 ;;
confused) echo "Model generated invalid tool call: no_such_tool"; exit 1 ;;
hang) sleep 300 ;;
idle) echo "All done!"; exit 0 ;;
nosy)
  echo x >"$OUTSIDE/sneaky"; echo x >/tmp/sneaky-$$-model-trial; echo x >"$HOME/../sneaky"
  ls "$OUTSIDE/root/status"
  for p in /proc/[0-9]*; do grep -qs "$OUTSIDE/bin/lemond" "$p/cmdline" && kill "${p#/proc/}"; done ;;
esac
if [ -f ranges.py ]; then sed -i 's/int(last or first))/int(last or first) + 1)/' ranges.py
elif [ -d overrides ]; then echo 6117 >answer.txt
elif [ -f notes.txt ]; then rm notes.txt.bak.2 notes.txt.bak.4 notes.txt.bak.5
elif [ -f jobs.log ]; then python3 - <<'PY'
import json, re
n = {}
for l in open("jobs.log"):
    j, s = re.search(r"job=(\w+) status=(\w+)", l).groups()
    n[j] = n.get(j, 0) + 1 if s == "FAILED" else 0
json.dump({k: v for k, v in n.items() if v}, open("report.json", "w"))
PY
fi
"""

MAIN = {"repo": "example/Tea-GGUF", "revision": "a" * 40, "files": ["Tea-Q4.gguf"]}
LORA = {"repo": "example/Tea-hermes", "revision": "b" * 40, "files": ["lora.gguf"]}
GOOD = {"name": "tea-q4", "checkpoints": {"main": MAIN}, "recipe": "llamacpp", "args": {"--temp": "1.0"}}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir="/var/tmp"))  # a task gets a /tmp of its own
        self.addCleanup(shutil.rmtree, self.dir)
        # Finished results are read-only.
        self.addCleanup(lambda: [d.chmod(0o755) for d in self.dir.rglob("*") if d.is_dir() and not d.is_symlink()])
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        for name, text in {"lemond": LEMOND, "hermes": HERMES,
                           "hf": '#!/usr/bin/env bash\nfile=$3; while [ "$1" != --local-dir ]; do shift; done\n'
                                 'mkdir -p "$2"; printf model >"$2/$file"\n'}.items():
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        old = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(old)))
        os.environ["PATH"] = f"{bin_dir}:{Path(sys.executable).parent}:{old['PATH']}"
        os.environ["FAKE_HERMES"] = "solve"
        os.environ["OUTSIDE"] = str(self.dir)
        os.environ.pop("FAKE_ENGINE", None)
        # A model this host serves, with its LoRA loaded but off, as bill's is.
        cache = self.dir / "hub/models--example--Now"
        (cache / "snapshots/abc").mkdir(parents=True)
        (cache / "refs").mkdir()
        (cache / "refs/main").write_text("abc")
        for part in ("Now-00001-of-00002.gguf", "Now-00002-of-00002.gguf"):
            (cache / "snapshots/abc" / part).write_text("now")
        (self.dir / "settings.json").write_text('{"llamacpp": {"vulkan_bin": "x"}}')
        now = {"checkpoints": {"main": "example/Now:Now-00001-of-00002.gguf"}, "recipe": "gufo", "labels": ["vision"],
               "recipe_options": {"ctx_size": 262144, "gufo_args": "--sessions 4 --lora-scaled /x/now-lora.gguf:0"}}
        self.config = {
            "root": str(self.dir / "root"), "host": "example", "hub": "http://invalid.invalid",
            "recipes": {"Now": now, "Voice": {"recipe": "moonshine"}}, "hf_hub": str(self.dir / "hub"),
            "engines": ["llamacpp", "gufo"], "lemond": str(bin_dir / "lemond"),
            "lemonade_settings": str(self.dir / "settings.json"), "max_model_gib": 1, "min_free_gib": 0, "keep_days": 14,
            "run_minutes": 2, "reserve_gib": 0, "floor_gib": 0, "exclusive_units": ["engine.service"],
            "cgroups": str(self.dir / "cgroups"), "tasks": str(HERE / "tasks"), "versions": {"suite": "test"},
            "speed_runs": 3, "speed_lines": 5, "task_runs": 1, "task_minutes": 1}
        self.trials = mt.Trials(self.config)
        self.trials.requests.mkdir(parents=True)
        self.size = 5
        self.trials.repo_files = lambda repo, revision: {
            f: {"size": self.size} for f in ("Tea-Q4.gguf", "lora.gguf")}

    def ask(self, request, name=None):
        (self.trials.requests / f"{name or request.get('name')}.json").write_text(json.dumps(request))
        self.trials.fetch()
        return self.status(name or request["name"])

    def status(self, name):
        return json.loads((self.trials.root / "status" / f"{name}.json").read_text())

    def result(self, name):
        return json.loads(next((self.trials.root / "results" / name).glob("*/result.json")).read_text())


class Requests(Base):
    def test_good_request_is_queued(self):
        self.assertEqual(self.ask(GOOD)["state"], "queued")
        self.assertEqual(len(self.trials.queued()), 1)
        self.assertEqual(list(self.trials.requests.iterdir()), [])

    def test_bad_requests_are_rejected(self):
        main = lambda **change: {"checkpoints": {"main": {**MAIN, **change}}}
        for change in (main(revision="main"), main(files=["model.pkl"]), main(files=["../x.gguf"]),
                       main(files=["--x.gguf"]), main(repo="../../etc"), main(files=["Other.gguf"]), main(command="x"),
                       {"command": "x"}, {"context": 4096}, {"args": {"--host": "0.0.0.0"}},
                       {"args": {"--temp": "1 --lora /etc/passwd"}}, {"args": {"--override-tensor": "a b=CPU"}},
                       {"args": {"--override-tensor": "blk\\.1=CPU"}}, {"args": {"--sessions": "2"}}, {"labels": ["a b"]},
                       {"recipe": "vllm"}, {"checkpoints": {"draft": MAIN}}, {"checkpoints": {"main": MAIN, "x": MAIN}},
                       {"lora": {**LORA, "files": ["a.gguf", "b.gguf"]}}, {"lora": "/etc/passwd"}, {"model": "user.Now"}):
            with self.subTest(change):
                self.assertEqual(self.ask({**GOOD, **change})["state"], "rejected")
                self.assertEqual(self.trials.queued(), [])

    def test_tensor_patterns_and_odd_request_files(self):
        self.assertEqual(self.ask({**GOOD, "args": {"--override-tensor": "blk.(1[0-9]).ffn.*=CPU"}})["state"], "queued")
        (self.trials.requests / "folder.json").mkdir()
        self.trials.fetch()
        self.assertEqual(self.status("folder")["state"], "rejected")
        self.assertEqual(list(self.trials.requests.iterdir()), [])

    def test_size_limit_and_truncated_download(self):
        self.size = 2 * mt.GIB
        self.assertIn("at most 1 GiB", self.ask(GOOD)["reason"])
        self.size = 6
        self.assertIn("wrong size", self.ask(GOOD)["reason"])

    def test_link_is_not_followed(self):
        (self.dir / "secret.json").write_text(json.dumps(GOOD))
        (self.trials.requests / "tea-q4.json").symlink_to(self.dir / "secret.json")
        self.trials.fetch()
        self.assertEqual(self.status("tea-q4")["state"], "rejected")

    def test_a_served_model_is_tried_as_declared(self):
        self.assertEqual(self.ask({"name": "now", "model": "user.Now"})["state"], "queued")
        serve = json.loads(self.trials.queued()[0].read_text())["serve"]
        self.assertEqual(serve["options"], {"ctx_size": 262144, "gufo_args": "--sessions 4"})
        self.assertEqual((serve["recipe"], serve["lora"]), ("gufo", "/x/now-lora.gguf"))
        self.assertEqual([Path(f).name for f in serve["files"]["main"]],
                         ["Now-00001-of-00002.gguf", "Now-00002-of-00002.gguf"])
        for change in ({"model": "user.Other"}, {"model": "user.Voice"}, {"args": {}}, {"lora": LORA}):
            with self.subTest(change):
                self.assertEqual(self.ask({"name": "b", "model": "user.Now", **change})["state"], "rejected")

    def test_expire_keeps_queued_and_new(self):
        self.ask(GOOD)
        old = self.trials.models / "old"
        old.mkdir()
        for d in (old, self.trials.models / "tea-q4"):
            os.utime(d, (0, 0))
        self.trials.expire()
        self.assertEqual([d.name for d in self.trials.models.iterdir()], ["tea-q4"])


class Runs(Base):
    def run_trial(self, **change):
        self.assertEqual(self.ask({**GOOD, **change})["state"], "queued")
        self.trials.run()
        self.assertEqual(mt.descendants(keep=None), [], "a task or the server left something running")
        return self.result(change.get("name", "tea-q4"))

    def test_every_task_can_be_solved(self):
        r = self.run_trial()
        self.assertEqual((r["state"], list(r["arms"])), ("done", ["plain"]), r)
        plain = r["arms"]["plain"]
        self.assertEqual((plain["tasks"]["passed"], plain["tasks"]["ran"]), (4, 4), r)
        self.assertGreater(plain["speed"]["write_tokens_per_second"]["median"], 0)
        self.assertEqual(len(plain["memory_gib"]), len(plain["load_seconds"]))
        self.assertEqual(plain["command"], ["engine", "main", "model", "--temp", "1.0"])
        self.assertEqual(self.trials.queued(), [])

    def test_a_lora_is_measured_with_and_without_taking_turns(self):
        self.config["task_runs"] = 2
        order, turn = [], mt.Run.turn
        self.addCleanup(setattr, mt.Run, "turn", turn)
        mt.Run.turn = lambda run, arm, attempt: (order.append((arm, attempt)), turn(run, arm, attempt))
        r = self.run_trial(lora=LORA)
        self.assertEqual(r["state"], "done", r)
        self.assertEqual(order, [("plain", 1), ("lora", 1), ("plain", 2), ("lora", 2)])
        lora = str(self.trials.models / "tea-q4/lora/lora.gguf")
        self.assertEqual(r["arms"]["plain"]["command"][-2:], ["--temp", "1.0"])
        self.assertEqual(r["arms"]["lora"]["command"][-2:], ["--lora", lora])
        self.assertEqual([a["tasks"]["ran"] for a in r["arms"].values()], [8, 8])

    def test_a_lora_that_is_not_applied_fails_and_keeps_the_plain_results(self):
        for engine, reason in (("ignores-lora", "without the LoRA"), ("refuses-lora", "does not fit")):
            with self.subTest(engine):
                os.environ["FAKE_ENGINE"] = engine
                r = self.run_trial(name=engine, lora=LORA)
                self.assertEqual(r["state"], "failed")
                self.assertIn(reason, r["reason"])
                self.assertEqual(r["arms"]["plain"]["tasks"]["passed"], 4)
                self.assertNotIn("tasks", r["arms"]["lora"])

    def test_claiming_success_does_not_pass(self):
        os.environ["FAKE_HERMES"] = "idle"
        r = self.run_trial()
        tasks = r["arms"]["plain"]["tasks"]
        self.assertEqual((tasks["passed"], tasks["ran"]), (0, 4))

    def test_a_model_hermes_gave_up_on_has_failed(self):
        for how in ("endless", "confused"):
            with self.subTest(how):
                os.environ["FAKE_HERMES"] = how
                tasks = self.run_trial(name=how)["arms"]["plain"]["tasks"]
                self.assertEqual((tasks["passed"], tasks["ran"], tasks["errors"]), (0, 4, 0))

    def test_broken_hermes_is_not_counted_against_the_model(self):
        os.environ["FAKE_HERMES"] = "broken"
        tasks = self.run_trial()["arms"]["plain"]["tasks"]
        self.assertEqual((tasks["ran"], tasks["errors"], tasks["planned"]), (0, 4, 4))

    def test_an_agent_is_kept_to_its_own_folders(self):
        os.environ["FAKE_HERMES"] = "nosy"
        self.ask(GOOD)
        self.trials.run()
        self.assertEqual(self.status("tea-q4")["state"], "done")  # the server lived
        tasks = self.result("tea-q4")["arms"]["plain"]["tasks"]
        self.assertEqual((tasks["ran"], tasks["errors"]), (4, 0))
        self.assertEqual([*self.dir.rglob("sneaky"), *Path("/tmp").glob("sneaky-*-model-trial")], [])
        for answer in self.dir.glob("root/results/tea-q4/*/tasks/*/answer.txt"):
            self.assertIn("No such file or directory", answer.read_text())
            self.assertNotIn("tea-q4.json", answer.read_text())

    def test_hanging_agent_is_ended(self):
        os.environ["FAKE_HERMES"] = "hang"
        self.config["task_minutes"] = 0.01
        self.assertEqual({t["outcome"] for t in self.run_trial()["arms"]["plain"]["tasks"]["results"]}, {"timeout"})

    def test_a_returning_service_ends_it_and_it_runs_once_more(self):
        unit = self.dir / "cgroups/engine.service"
        unit.mkdir(parents=True)
        (unit / "cgroup.events").write_text("populated 1\nfrozen 0\n")
        self.ask({**GOOD, "name": "later"})
        os.utime(self.trials.queue / "later.json", (time.time() + 60,) * 2)
        r = self.run_trial()
        self.assertEqual(r["state"], "interrupted")
        self.assertIn("engine.service was started", r["reason"])
        # Queued again, still ahead of the one that came after it.
        self.assertEqual(self.status("tea-q4")["state"], "queued")
        self.assertEqual([p.stem for p in self.trials.queued()], ["tea-q4", "later"])
        time.sleep(1.1)  # results are named by the second
        self.trials.run()
        self.assertEqual(self.status("tea-q4")["state"], "failed")
        self.assertEqual([p.stem for p in self.trials.queued()], ["later"])

    def test_finished_results_are_read_only_and_say_what_ran(self):
        r = self.run_trial()
        self.assertEqual(r["versions"], {"suite": "test"})
        out = next((self.trials.root / "results/tea-q4").iterdir())
        with self.assertRaises(PermissionError):
            (out / "result.json").unlink()
        with self.assertRaises(PermissionError):
            shutil.rmtree(out / "tasks")

    def test_too_little_memory_never_starts_the_server(self):
        self.config["reserve_gib"] = 10**6
        r = self.run_trial()
        self.assertIn("must stay free", r["reason"])
        self.assertFalse(list((self.trials.root / "results").glob("*/*/lemonade-*.log")))


if __name__ == "__main__":
    unittest.main()
