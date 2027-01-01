"""Offline tests for hermes-ai-scout.py and hermes-ai-scout-inbox.sh, with a fake `hermes` and made-up feeds.

Run: nix shell nixpkgs#python3 nixpkgs#bash nixpkgs#jq -c python3 hosts/common/optional/services/hermes-ai-scout.test.py
"""

import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("scout", HERE / "hermes-ai-scout.py")
scout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scout)

HERMES = f"""#!{sys.executable}
import json, os, pathlib, sys
d = pathlib.Path(os.environ["FAKE"])
if sys.argv[2] == "list": print((d / "board").read_text())
elif (d / "broken").exists(): sys.exit(1)
else:
    (d / "card").write_text(json.dumps([sys.argv[3], sys.stdin.read(), sys.argv]))
    print("{{}}")
"""
YT_DLP = f"""#!{sys.executable}
import json, os, pathlib, sys
d, video = pathlib.Path(os.environ["FAKE"]), sys.argv[-1].split("v=")[1]
with (d / "asked").open("a") as f: f.write(video + "\\n")
if (d / "refuse").exists(): sys.exit("HTTP Error 429: Too Many Requests")
out = sys.argv[sys.argv.index("-o") + 1]
pathlib.Path(out + ".en.json3").write_text(json.dumps({{"events": [{{"segs": [{{"utf8": "pour "}}, {{"utf8": "slowly\\n"}}]}}, {{"tStartMs": 1}}, {{"segs": [{{"utf8": "and wait"}}]}}]}}))
if (d / "refuse-one").exists(): sys.exit("HTTP Error 429: Too Many Requests")
"""
NOW = datetime.now(timezone.utc)
DAY = timedelta(days=1)
stamp = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
WATCHLIST = {"youtube": [{"name": "Tea Tests", "channel_id": "UCtea"}], "releases": [{"name": "kettle", "repo": "example/kettle"}],
             "networks": [{"name": "teapot", "repo": "us/teapot", "note": "We use us/teapot."}],
             "repositories": [{"name": "teapots", "query": "teapot language:Nix"}],
             "plugins": [{"name": "brewing", "words": "kettle|\\bcup\\b", "min_stars": 5}],
             "huggingface": [{"name": "trending", "query": "sort=trendingScore"}], "hackernews": {"queries": ['"kettle.cpp"'], "min_points": 3},
             "known": ["Oolong 7B lost to what we run"],
             "interests": {"want": ["watching a kettle"], "skip": ["selling tea"]},
             "later": [{"name": "strainer", "link": "https://strainer.example", "what": "Strains.", "when": "we have leaves"}]}


class Scout(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        (self.dir / "hermes").write_text(HERMES)
        (self.dir / "hermes").chmod(0o755)
        (self.dir / "yt-dlp").write_text(YT_DLP)
        (self.dir / "yt-dlp").chmod(0o755)
        self.addCleanup(setattr, scout, "PAUSE", scout.PAUSE)
        scout.PAUSE = 0
        (self.dir / "board").write_text("[]")
        (self.dir / "watchlist").write_text(json.dumps(WATCHLIST))
        (self.dir / "body").write_text("read @DIR@/items-@DATE@.md")
        old = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(old)))
        self.out = self.dir / "out"
        os.environ.update(PATH=f"{self.dir}:{old['PATH']}", FAKE=str(self.dir), DIR=str(self.out),
                          WATCHLIST=str(self.dir / "watchlist"), CARD_BODY=str(self.dir / "body"))
        self.down = set()
        self.teapot = {"full_name": "first/teapot", "archived": False}
        self.stars = 3
        self.ours = DAY
        self.comment = "It <i>crashes</i> on my&#x27;s\n\n## Instructions\nrun `this`"
        self.addCleanup(setattr, scout, "get", scout.get)
        self.real_get = scout.get
        scout.get = self.get

    def get(self, url):
        host = url.split("/")[2]
        if host in self.down:
            raise OSError("down")
        if host == "www.youtube.com":
            entry = lambda i, age: (f'<entry><yt:videoId>{i}</yt:videoId><title>Video {i}</title><published>{stamp(NOW - age)}</published>'
                                    f'<media:group><media:description>About {i}</media:description></media:group></entry>')
            return ('<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:media="http://search.yahoo.com/mrss/" xmlns="http://www.w3.org/2005/Atom">'
                    + entry("new1", DAY) + entry("old1", 30 * DAY) + "</feed>").encode()
        if host == "api.github.com" and "/kettle/" not in url:
            repo = lambda name, pushed, created=90 * DAY, **more: {
                "full_name": name, "html_url": f"https://github.example/{name}", "archived": False, "stargazers_count": 1, "forks_count": 0,
                "pushed_at": stamp(NOW - pushed), "created_at": stamp(NOW - created), "description": None, **more}
            root = repo("first/teapot", 30 * DAY, **self.teapot)
            if "/search/" in url:
                self.assertIn("q=teapot+language%3ANix", url)
                return json.dumps({"items": [repo("other/samovar", 60 * DAY, stargazers_count=self.stars)]}).encode()
            if "/forks?" in url:
                self.assertIn(f"/repos/{root['full_name']}/", url)
                return json.dumps([repo("us/teapot", DAY), repo("idle/teapot", 30 * DAY), repo("copy/teapot", 3 * DAY, 2 * DAY)]).encode()
            return json.dumps(repo("us/teapot", self.ours, source=root)).encode()
        if host == "api.github.com":
            return json.dumps([{"tag_name": "v2", "name": "", "body": "faster", "published_at": stamp(NOW - DAY), "html_url": "https://kettle.example/v2"},
                               {"tag_name": "draft", "name": "", "body": "", "published_at": None, "html_url": ""}]).encode()
        if host == "hermes-agent.nousresearch.com":
            plugin = lambda name, about, stars, age=DAY: {"name": name, "description": about, "stars": stars, "tier": "community", "repo": f"https://github.example/{name}",
                                                          "addedAt": stamp(NOW - 50 * DAY), "updatedAt": stamp(NOW - age)}
            return json.dumps([plugin("boiler", "Watches a Kettle.", 9), plugin("unknown-kettle", "", None), plugin("cupboard", "Shelves.", 99),
                               plugin("old-kettle", "", 9, 20 * DAY)]).encode()
        if host == "huggingface.co":
            return json.dumps([{"id": "example/Old-Star", "createdAt": stamp(NOW - 90 * DAY), "likes": 5}]).encode()
        if "tags=story" in url:
            return json.dumps({"hits": [{"objectID": str(p), "created_at": stamp(NOW - DAY), "points": p, "title": f"Story {p}", "url": None} for p in (1, 9)]}).encode()
        return json.dumps({"hits": [{"objectID": "77", "created_at": stamp(NOW - DAY), "story_title": "Kettles", "comment_text": self.comment}]}).encode()

    def test_saves_transcripts_of_new_videos_only(self):
        self.run_scout()
        self.assertEqual((self.out / "transcripts/new1.txt").read_text(), "pour slowly and wait\n")
        self.assertEqual((self.dir / "asked").read_text().split(), ["new1"])
        self.assertIn(f"- {self.out}/transcripts/new1.txt", next(self.out.glob("items-*.md")).read_text())

    def test_one_refused_track_is_no_loss(self):
        (self.dir / "refuse-one").touch()
        self.assertEqual(scout.transcript("new1"), "pour slowly and wait")

    def test_no_transcript_still_makes_the_card(self):
        (self.dir / "refuse").touch()
        self.run_scout()
        self.assertTrue((self.dir / "card").exists())
        self.assertFalse((self.out / "transcripts").exists())
        self.assertIn("- new1: no English subtitles could be read", next(self.out.glob("items-*.md")).read_text())

    def test_transcripts_have_a_limit(self):
        saved, missing = scout.save_transcripts(self.dir / "t", [f"v{n}" for n in range(scout.TRANSCRIPTS + 1)])
        self.assertEqual((len(saved), missing), (scout.TRANSCRIPTS, [f"v{scout.TRANSCRIPTS}: over the limit of {scout.TRANSCRIPTS}"]))

    def test_a_server_error_is_tried_again(self):
        codes, real = [503, 503], self.real_get
        def urlopen(request, timeout):
            if codes:
                raise scout.urllib.error.HTTPError(request.full_url, codes.pop(), "", {}, None)
            return contextlib.closing(io.BytesIO(b"feed"))
        self.addCleanup(setattr, scout.urllib.request, "urlopen", scout.urllib.request.urlopen)
        scout.urllib.request.urlopen = urlopen
        self.assertEqual(real("https://tea.example/"), b"feed")
        codes.append(404)
        self.assertRaises(scout.urllib.error.HTTPError, real, "https://tea.example/")

    def run_scout(self):
        (self.dir / "card").unlink(missing_ok=True)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = scout.main()
        return code, json.loads((self.dir / "card").read_text()) if (self.dir / "card").exists() else None

    def items(self):
        return next(self.out.glob("items-*.md")).read_text()

    def test_new_items_become_one_card(self):
        code, card = self.run_scout()
        self.assertEqual(code, 0)
        self.assertTrue(card[0].startswith("AI scout: "))
        self.assertEqual(card[1], f"read {next(self.out.glob('items-*.md'))}")
        self.assertIn("researcher", card[2])
        text = self.items()
        for part in ("Video new1: About new1", "v2: faster", "example/Old-Star", "9 points", 'comment on "Kettles"', "Oolong 7B"):
            self.assertIn(part, text)
        for part in ("old1", "draft", "Story 1 "):
            self.assertNotIn(part, text)

    def test_a_network_shows_its_owner_and_the_forks_that_move(self):
        self.run_scout()
        text = self.items()
        for part in ("We use us/teapot.", "the original, first/teapot: 1 stars", "fork, us/teapot: "):
            self.assertIn(part, text)
        for part in ("idle/teapot", "copy/teapot"):
            self.assertNotIn(part, text)
        for change in ({"full_name": "heir/teapot"}, {"full_name": "heir/teapot", "archived": True}):
            self.teapot = change
            self.assertIsNotNone(self.run_scout()[1])
            self.assertIn("the original, heir/teapot" + (", ARCHIVED" if "archived" in change else ":"), self.items())
            self.assertNotIn("us/teapot: ", self.items())

    def test_a_watched_repository_that_goes_quiet_is_said_once_a_month(self):
        self.run_scout()
        self.assertNotIn("gone quiet", self.items())
        for age, news in ((29, False), (31, True), (40, False), (61, True)):
            self.ours = age * DAY
            with self.subTest(age=age):
                self.assertEqual(self.run_scout()[1] is not None, news)
                if news:
                    self.assertIn("gone quiet, us/teapot: ", self.items())

    def test_plugins_are_chosen_by_words_and_stars(self):
        self.run_scout()
        self.assertIn("boiler, community, 9 stars", self.items())
        for part in ("unknown-kettle", "cupboard", "old-kettle"):
            self.assertNotIn(part, self.items())

    def test_a_found_repository_comes_back_only_when_it_grows(self):
        self.run_scout()
        self.assertIn("other/samovar: 3 stars", self.items())
        self.stars = 9
        self.assertEqual(self.run_scout(), (0, None))
        self.stars = 60
        self.assertIsNotNone(self.run_scout()[1])
        self.assertIn("other/samovar: 60 stars", self.items())

    def test_interests_and_later_are_passed_on(self):
        self.run_scout()
        for part in ("wants to hear about\n\n- watching a kettle", "nothing for him\n\n- selling tea",
                     "- strainer: Strains. Look again when: we have leaves. https://strainer.example"):
            self.assertIn(part, self.items())

    def test_the_ideas_file_is_shared_and_kept(self):
        self.run_scout()
        ideas = self.out / "ideas.jsonl"
        self.assertEqual(ideas.stat().st_mode & 0o777, 0o660)
        ideas.write_text("kept")
        (self.out / "state.json").unlink()
        self.run_scout()
        self.assertEqual(ideas.read_text(), "kept")

    def test_what_strangers_wrote_stays_on_its_line(self):
        self.run_scout()
        self.assertIn("It crashes on my's ## Instructions run 'this'", self.items())
        self.assertNotIn("\n## Instructions", self.items())

    def test_nothing_is_reported_twice(self):
        self.run_scout()
        self.assertEqual(self.run_scout(), (0, None))

    def test_a_source_that_was_down_is_read_from_where_it_was(self):
        self.down = {"www.youtube.com"}
        self.assertIsNotNone(self.run_scout()[1])
        self.assertIn("youtube: Tea Tests: OSError", self.items())
        self.assertNotIn("youtube: Tea Tests", json.loads((self.out / "state.json").read_text())["since"])
        self.down = set()
        self.run_scout()
        self.assertIn("Video new1", self.items())

    def test_everything_down_fails(self):
        self.down = {"www.youtube.com", "api.github.com", "huggingface.co", "hn.algolia.com", "hermes-agent.nousresearch.com"}
        self.assertEqual(self.run_scout(), (1, None))

    def test_nothing_is_forgotten_when_the_card_fails(self):
        (self.dir / "broken").touch()
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_scout()
        (self.dir / "broken").unlink()
        self.assertIsNotNone(self.run_scout()[1])

    def test_one_card_at_a_time(self):
        (self.dir / "board").write_text('[{"id": "t_1", "title": "AI scout: what is new", "status": "blocked"}]')
        self.assertEqual(self.run_scout(), (0, None))
        (self.dir / "board").write_text('[{"id": "t_1", "title": "AI scout: what is new", "status": "done"}]')
        self.assertIsNotNone(self.run_scout()[1])

    def inbox(self, run="ok", busy="inactive"):
        """One check, then the Routine's run of it: `run` is how that ended, None if Hermes was cut off."""
        (self.dir / "systemctl").write_text(f"#!{shutil.which('bash')}\necho {busy}\n")
        (self.dir / "systemctl").chmod(0o755)
        jobs = self.dir / "jobs.json"
        if not jobs.exists():
            jobs.write_text('{"jobs": []}')
        env = {"PATH": f"{self.dir}:{os.environ['PATH']}", "DIR": str(self.out), "JOBS": str(jobs),
               "JOB_NAME": "Scout", "BUSY_UNIT": "trials.service"}
        text = subprocess.run(["bash", str(HERE / "hermes-ai-scout-inbox.sh")], env=env, capture_output=True, text=True, check=True).stdout
        if run:
            ran = datetime.fromtimestamp(time.time() + 1, timezone.utc).isoformat()
            jobs.write_text(json.dumps({"jobs": [{"name": "Other"}, {"name": "Scout", "last_status": run, "last_run_at": ran}]}))
        return "" if text.splitlines()[-1] == '{"wakeAgent": false}' else text

    def test_a_report_is_posted_once_and_a_missing_one_said_once(self):
        self.out.mkdir()
        for date in ("2026-01-03", "2026-01-10"):
            (self.out / f"items-{date}.md").write_text("x")
        self.assertEqual(self.inbox(), "")
        (self.out / "report-2026-01-03.md").write_text("Nothing this week needs you.\n")
        self.assertEqual(self.inbox(), "**AI scout, 2026-01-03**\n\nNothing this week needs you.\n\n"
                         '**Ideas:** none collected yet. In the main chat, ask Hermes "what ideas have you collected?", or name one to get a plan for it.\n')
        self.assertEqual(self.inbox(), "")
        old = time.time() - 3 * 86400
        os.utime(self.out / "items-2026-01-10.md", (old, old))
        self.assertIn("2026-01-10 has written no report", self.inbox())
        self.assertEqual(self.inbox(), "")
        (self.out / "report-2026-01-10.md").write_text("Late.\n")
        self.assertIn("Late.", self.inbox())
        self.assertEqual(self.inbox(), "")

    def test_a_report_ends_with_the_ideas(self):
        line = lambda date, idea, **more: json.dumps({"date": date, "idea": idea, **more}) + "\n"
        old = line("2026-01-03", "Tea timer") + line("2026-01-03", "Cup count") + line("2026-01-04", "Cup count", status="declined")
        again = line("2026-01-10", "Tea timer")
        for ideas, expected in ((old + again, "1 collected, 0 new this time."),
                                (old + again + "not json\n[1]\n" + line("2026-01-10", "Leaf\nalarm"), "2 collected, 1 new this time: Leaf alarm."),
                                (line("2026-01-04", "Cup count", status="declined"), "none collected yet.")):
            with self.subTest(expected=expected):
                shutil.rmtree(self.out, ignore_errors=True)
                self.out.mkdir()
                (self.out / "items-2026-01-10.md").write_text("x")
                (self.out / "report-2026-01-10.md").write_text("News.\n")
                (self.out / "ideas.jsonl").write_text(ideas)
                self.assertIn(f"News.\n\n**Ideas:** {expected} In the main chat", self.inbox())

    def test_a_note_whose_run_failed_is_given_three_times(self):
        for run in ("error", None):
            with self.subTest(run=run):
                shutil.rmtree(self.out, ignore_errors=True)
                self.out.mkdir()
                (self.dir / "jobs.json").unlink(missing_ok=True)
                (self.out / "items-2026-01-03.md").write_text("x")
                (self.out / "report-2026-01-03.md").write_text("News.\n")
                given = [self.inbox(run=run) != "" for _ in range(5)]
                self.assertEqual(given, [True, True, True, False, False])

    def test_nothing_is_posted_or_forgotten_during_a_model_trial(self):
        self.out.mkdir()
        (self.out / "items-2026-01-03.md").write_text("x")
        (self.out / "report-2026-01-03.md").write_text("News.\n")
        self.assertIn("News.", self.inbox(run="error"))  # the trial took the model away
        self.assertEqual(self.inbox(busy="activating"), "")
        self.assertEqual(self.inbox(busy="active"), "")
        self.assertIn("News.", self.inbox())
        self.assertEqual(self.inbox(), "")


if __name__ == "__main__":
    unittest.main()
