"""What an update changed and what it still needs (lib/sbnews.py, share/whatsnew, share/update-steps). Stdlib only, no root."""
import importlib.machinery
import importlib.util
import os
import re
import shutil
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
sys.path.insert(0, os.path.join(ROOT, "lib"))
import sbadminproblems  # noqa: E402
import sbcommon as sb  # noqa: E402
import sbnews as N  # noqa: E402
import sbproblems as P  # noqa: E402
import sbwebowner  # noqa: E402
from test_ui_lint import BANNED  # noqa: E402

NOW, HOUR = 1_800_000_000, 3600
SHIPPED = os.path.join(ROOT, "share", "update-steps")
WHATSNEW = os.path.join(ROOT, "share", "whatsnew")
STEP = '''since = "3.1.0"
title = "Backups go to the new place"
why = "The old one closes."
do = "Move them."
restarts = "Nothing."
by = "agent"
[[when]]
check = "file"
path = "{d}/old"
[[done]]
check = "file"
path = "{d}/new"
matches = "^place=new$"
'''


class Here(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="sbnews-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.steps = os.path.join(self.d, "update-steps")
        os.makedirs(self.steps)
        for what in (mock.patch.object(N, "STEPS", os.path.join(self.d, "state.json")),
                     mock.patch.object(N, "OPTIONS", os.path.join(self.d, "options.json")),
                     mock.patch.object(sb, "NIX_SETTINGS", os.path.join(self.d, "settings.conf")),
                     mock.patch.object(sb, "SHARE_DIR", self.d),
                     mock.patch.object(sb, "log_event", lambda *a, **k: None)):
            what.start()
            self.addCleanup(what.stop)

    def put(self, name, text=""):
        with open(os.path.join(self.d, name), "w") as f:
            f.write(text)

    def step(self, text=STEP, name="new-place"):
        self.put(f"update-steps/{name}.toml", text.replace("{d}", self.d))

    def look(self, now=NOW, cfg=None):
        return {n: s["state"] for n, s in N.check(cfg or {}, now).items()}


class Steps(Here):
    def test_open_until_its_own_check_passes_and_then_done_for_good(self):
        self.step()
        self.assertEqual(self.look(), {})                       # doesn't need it
        self.put("old")
        self.assertEqual(self.look(), {"new-place": "open"})
        os.remove(os.path.join(self.d, "old"))                  # half done: `when` no longer holds, `done` not yet
        self.assertEqual(self.look(NOW + HOUR), {"new-place": "open"})
        self.assertEqual(N.state()["new-place"]["since"], NOW)
        self.put("new", "x=1\nplace=new\n")
        self.assertEqual(self.look(NOW + 2 * HOUR), {"new-place": "done"})
        self.put("old")                                         # a person chose otherwise later
        os.remove(os.path.join(self.d, "new"))
        self.assertEqual(self.look(NOW + 3 * HOUR), {"new-place": "done"})

    def test_a_check_that_cannot_be_made_is_neither_yes_nor_no(self):
        for bad in ('check = "option"\nname = "gone.option"\nset = true', 'check = "command"\nrun = ["/nonexistent/program"]',
                    'check = "command"\nrun = ["sh", "-c", "exit 7"]'):
            self.step(STEP.replace('check = "file"\npath = "{d}/old"', bad))
            self.assertEqual(self.look(), {"new-place": "unknown"}, bad)
            self.assertEqual(N.open_steps(), [])
        self.put("old")
        self.step(STEP)
        self.look()
        self.step(STEP.replace('check = "file"\npath = "{d}/new"\nmatches = "^place=new$"', 'check = "option"\nname = "x"\nset = true'))
        self.assertEqual(self.look(), {"new-place": "open"})    # never done because nobody could tell
        self.assertIn("KeyError", N.state()["new-place"]["error"])

    def test_a_broken_file_hides_no_other_and_a_step_no_longer_shipped_is_forgotten(self):
        self.put("old")
        self.step()
        self.step("since = [", "broken")
        self.step(STEP.replace('by = "agent"', 'by = "nobody"'), "wrong")
        self.assertEqual(self.look(), {"new-place": "open"})
        os.remove(os.path.join(self.steps, "new-place.toml"))
        self.assertEqual(self.look(), {})

    def test_every_check(self):
        self.put("options.json", '{"a.b": {"set": false, "value": 4}, "keys": {"set": true}}')
        self.put("settings.conf", "# x\nBOXES=birchbox,oakbox\n")
        two = {"BOXES": "birchbox=100.64.0.1 oakbox=100.64.0.2", "BOX_ROLE": "secondary"}
        for c, cfg, want in (
                ({"check": "option", "name": "a.b", "set": False}, {}, True), ({"check": "option", "name": "a.b", "set": True}, {}, False),
                ({"check": "option", "name": "a.b", "is": 4}, {}, True), ({"check": "option", "name": "keys", "is": 4}, {}, None),
                ({"check": "declared", "key": "BOXES"}, {}, True), ({"check": "declared", "key": "BOXES", "matches": "="}, {}, False),
                ({"check": "declared", "key": "MAIL_TO"}, {}, False), ({"check": "declared", "key": "MAIL_TO", "not": True}, {}, True),
                ({"check": "setting", "key": "BOX_ROLE", "is": "secondary"}, two, True), ({"check": "linked"}, two, True),
                ({"check": "linked"}, {"BOXES": "birchbox,oakbox"}, False), ({"check": "main"}, two, False),
                ({"check": "file", "path": self.d}, {}, True), ({"check": "file", "path": self.d + "/none"}, {}, False),
                ({"check": "command", "run": ["true"]}, {}, True), ({"check": "command", "run": ["false"]}, {}, False)):
            self.assertIs(N.holds([c], cfg)[0], want, c)

    def test_one_problem_for_all_machines_that_closes_with_the_step(self):
        self.step()
        self.put("old")
        seen = lambda t: N.seen(N.check({}, t), t)  # noqa: E731
        here = P.observe(P.observe({}, seen(NOW), NOW), seen(NOW + 2 * HOUR), NOW + 2 * HOUR)
        both = P.merge({"birchbox": list(here.values()), "oakbox": list(here.values())})
        self.assertEqual([p["on"] for p in both.values()], [["birchbox", "oakbox"]])
        key = P.plan(both, [], NOW + 2 * HOUR)                  # an agent gets it like any other problem
        self.assertEqual(N.find(key[:6]), "new-place")          # and finds what to do by its code
        self.assertNotIn("Move them", P.prompt(both[key], "/f", "/r", "/s"))
        self.put("new", "place=new")
        self.assertTrue(P.observe(here, seen(NOW + 3 * HOUR), NOW + 3 * HOUR)[key]["closed"])
        self.assertEqual(N.find("ffff"), "")

    def test_the_hourly_check_survives_a_bug_here_and_keeps_the_problem(self):
        loader = importlib.machinery.SourceFileLoader("sbhealth_n", os.path.join(ROOT, "lib", "sharedbox-health"))
        health = importlib.util.module_from_spec(importlib.util.spec_from_loader("sbhealth_n", loader))
        loader.exec_module(health)
        self.step()
        self.put("old")
        self.assertEqual(len(health.update_steps({})), 1)
        with mock.patch.object(N, "evaluate", side_effect=RuntimeError("bug")), mock.patch.object(sys, "stderr"):
            self.assertEqual(len(health.update_steps({})), 1)

    def test_the_owner_sees_it_and_who_does_it(self):
        self.step()
        self.put("old")
        self.look()
        btn = lambda *a, **k: ""  # noqa: E731
        with mock.patch.object(sb, "problem_agent", lambda cfg: False):
            self.assertIn("do the update step new-place", sbwebowner.update_section(btn))
        with mock.patch.object(sb, "problem_agent", lambda cfg: True):
            self.assertIn("An agent looks after it", sbwebowner.update_section(btn))


class Shipped(Here):
    """Every step and every text that ships."""
    def files(self):
        for n in sorted(os.listdir(SHIPPED)):
            with open(os.path.join(SHIPPED, n), "rb") as f:
                yield n.removesuffix(".toml"), tomllib.load(f)

    def test_steps_are_in_order(self):
        for name, d in self.files():
            self.assertEqual(N.step_problems(name, d), [], name)
            self.assertNotRegex(d["title"] + d.get("ask", ""), BANNED, name)
            self.assertLess(len(d["title"]), 100, name)
            if d["by"] == "person":     # what `box problems ask` lets through
                self.assertNotRegex(d["ask"], sbadminproblems.PLAIN, name)
                self.assertRegex(d["ask"], r"[.?!]\s", name)

    def test_texts_are_in_order(self):
        for n in os.listdir(WHATSNEW):
            self.assertRegex(n, r"^\d+\.\d+\.\d+\.md$")
            with open(os.path.join(WHATSNEW, n)) as f:
                text = f.read()
            self.assertTrue(N.parse_changes(text), n)
            for line in text.splitlines():
                self.assertRegex(line, r"^(## \S.*|- \S.*|  \S.*|)$", n)
                self.assertNotRegex(line, BANNED, n)

    def test_a_machine_that_3_0_joined_gets_the_step_and_others_dont(self):
        name = "linked-list-in-configuration"
        shutil.copy(os.path.join(SHIPPED, name + ".toml"), self.steps)
        self.put("settings.conf", "BOX_ROLE=secondary\nBOXES=birchbox=100.64.0.1 oakbox=100.64.0.2\n")   # declared on purpose
        self.assertEqual(self.look(), {})
        self.put("settings.conf", "BOX_ROLE=secondary\nBOXES=birchbox,oakbox\n")                         # what 3.0 wrote
        self.assertEqual(self.look(), {name: "open"})
        self.put("settings.conf", "BOX_ROLE=secondary\n")
        self.assertEqual(self.look(), {name: "open"})                                                     # not linked yet
        self.assertEqual(self.look(cfg={"BOXES": "birchbox=100.64.0.1 oakbox=100.64.0.2"}), {name: "done"})


class Changes(Here):
    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(self.d, "whatsnew"))
        for v in ("3.0.0", "3.1.0", "3.10.0", "3.2.0"):
            self.put(f"whatsnew/{v}.md", f"## New\n- In {v}\n  and more\n")

    def test_every_version_in_between(self):
        got = lambda *a: [v for v, _ in N.changes(*a)]  # noqa: E731
        for version, previous, want in (
                ("3.2.0", "3.0.0", ["3.2.0", "3.1.0"]), ("3.10.0", "3.2.0", ["3.10.0"]),
                ("3.1.3", "3.1.2", ["3.1.0"]),                   # newer packages only: the last one that said something
                ("3.1.0", "", ["3.1.0"]), ("", "", ["3.10.0"]),   # first update that records it; deployed by hand
                ("3.2.0-nightly.20270101.4", "3.1.0", ["3.2.0"]), ("3.1.0", "3.2.0", ["3.1.0"]), ("2.0.0", "", [])):
            self.assertEqual(got(version, previous), want, (version, previous))
        self.assertEqual(N.changes("3.0.0")[0][1], [("New", ["In 3.0.0 and more"])])

    def test_the_dashboard_says_it(self):
        with mock.patch.object(sb, "STATE_DIR", self.d), mock.patch("sbdistro.nixos_commit", lambda *a: "a" * 7):
            for commit, want in (("a" * 40, "Version 3.2.0,"), ("b" * 40, "Version <code>")):
                sb.write_json(os.path.join(self.d, "update.json"), {
                    "state": "done", "version": "nixos-v3.2.0", "previous": "nixos-v3.0.0", "commit": commit[:12],
                    "commit_full": commit, "finished": N.time.time()})
                self.assertIn(want, sbwebowner.update_section(lambda *a, **k: ""))
            sb.write_json(os.path.join(self.d, "update.json"), {
                "state": "done", "version": "nixos-v3.2.0", "previous": "nixos-v3.0.0", "commit_full": "a" * 40, "finished": 1})
            out = sbwebowner.update_section(lambda *a, **k: "")
        self.assertTrue(re.search(r"What changed in 3\.2\.0.*In 3\.2\.0 and more.*In 3\.1\.0 and more", out, re.S))


if __name__ == "__main__":
    unittest.main()
