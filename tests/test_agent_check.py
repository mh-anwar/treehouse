"""What agents need, tried as each account (lib/sbagentcheck.py): what counts as failed, when it runs, and how a failure
becomes one problem. The browser and the private screen are tried for real in nix/tests/screen.nix."""
import importlib.machinery
import importlib.util
import os
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401
import sbagentcheck as ac  # noqa: E402
import sbcommon as sb  # noqa: E402
import sbproblems  # noqa: E402


class Tried(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.home = self.t.name
        self.bin = os.path.join(self.home, ".local", "bin")
        os.makedirs(self.bin)
        self.env = ac.plain_env(self.home, "ada", os.getuid())
        self.addCleanup(self.t.cleanup)

    def put(self, name, text):
        p = os.path.join(self.bin, name)
        with open(p, "w") as f:
            f.write(text)
        os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR)

    def test_the_path_is_the_agents_own(self):
        self.assertEqual(self.env["PATH"], f"{self.home}/.local/bin:/usr/local/bin:/usr/bin:/bin")
        d = os.path.join(self.home, ".config", "systemd", "user")
        os.makedirs(d)
        with open(os.path.join(d, "sb-t3.service"), "w") as f:
            f.write("[Service]\nEnvironment=PATH=%h/tools:/usr/bin\n")
        self.assertEqual(ac.plain_env(self.home, "ada", 1)["PATH"], f"{self.home}/tools:/usr/bin")

    def test_a_tool_has_to_start(self):
        self.put("goodtool", "#!/bin/sh\necho 1.0\n")
        self.put("badtool", "#!/bin/sh\necho 'missing library' >&2\nexit 127\n")
        self.assertEqual(ac.tool("goodtool", self.env)["state"], "ok")
        self.assertEqual(ac.tool("badtool", self.env), {"name": "badtool", "state": "failed", "detail": "it doesn't start: missing library"})
        self.assertIn("PATH doesn't have it", ac.tool("notool", self.env)["detail"])

    def test_node_has_to_run_something(self):
        self.put("node", "#!/bin/sh\necho v24.0.0\n")        # answers --version, and nothing else
        self.assertEqual(ac.node(self.env)["state"], "failed")

    def test_a_browser_that_does_not_start(self):
        self.put("chromium", "#!/bin/sh\necho 'FATAL: No usable sandbox' >&2\nexit 1\n")
        r = ac.browser(self.home, self.env)
        self.assertEqual((r["state"], r["detail"]), ("failed", "it doesn't start: FATAL: No usable sandbox"))

    def test_what_was_not_tried_never_reads_as_working(self):
        r = [ac.item("jq", "ok"), ac.item("t3", "not-tried", "it is asleep"), ac.item("node", "failed", "no")]
        text = ac.text(r)
        self.assertIn("Not tried: T3: it is asleep", text)
        self.assertEqual(text.splitlines()[-1], "Tried, and works: jq")

    def test_a_check_that_breaks_is_not_tried(self):
        def t3():
            raise ValueError("odd")
        self.put("chromium", "#!/bin/sh\nexit 1\n")
        r = {x["name"]: x for x in ac.check(self.home, "ada", os.getuid(), [], t3, ["false"])}
        self.assertEqual(r["t3"]["state"], "not-tried")


class When(unittest.TestCase):
    def test_after_an_update_and_again_while_something_fails(self):
        ok = {"version": "2", "ts": 1000, "results": [ac.item("jq", "ok")]}
        bad = {"version": "2", "ts": 1000, "results": [ac.item("jq", "failed", "x")]}
        st = {"accounts": {"ada": ok, "bob": bad, "eve": dict(ok, version="1"), "dan": dict(ok, error="timed out")}}
        accts = ["ada", "bob", "eve", "dan", "new"]
        self.assertEqual(ac.due(st, accts, "2", 1000 + 60), ["eve", "new"])
        self.assertEqual(ac.due(st, accts, "2", 1000 + ac.AGAIN), ["bob", "eve", "dan", "new"])

    def test_an_accounts_reply_is_checked(self):
        self.assertTrue(ac.valid({"results": [ac.item("jq", "ok")]}))
        for bad in ({}, {"results": []}, {"results": [{"name": "jq", "state": "fine", "detail": ""}]},
                    {"results": [{"name": "a b", "state": "ok", "detail": ""}]}, {"results": [ac.item("jq", "ok")] * 81},
                    {"results": [{"name": "jq", "state": "ok", "detail": "x" * 301}]}):
            self.assertFalse(ac.valid(bad), bad)


class Listed(unittest.TestCase):
    def lines(self, **accounts):
        return ac.problems({"accounts": {n: {"results": r} for n, r in accounts.items()}})

    def test_one_problem_for_each_thing_whoever_has_it(self):
        gone = ac.item("browser", "failed", "it doesn't start: FATAL")
        self.assertEqual(self.lines(ada=[gone, ac.item("jq", "ok"), ac.item("t3", "not-tried", "asleep")], bob=[gone]),
                         ["agents can't use a browser (as ada, bob): it doesn't start: FATAL"])

        def key(line):
            c = sbproblems.classify(line, "birchbox", "ada")
            self.assertEqual(c["kind"], "agent-view")
            return c["key"]
        one = key(self.lines(ada=[gone])[0])
        self.assertEqual(one, key(self.lines(bob=[ac.item("browser", "failed", "it ended by itself")])[0]))
        self.assertNotEqual(one, key(self.lines(ada=[ac.item("node", "failed", "x")])[0]))

    def test_what_failed_for_an_account_that_is_gone_is_dropped(self):
        loader = importlib.machinery.SourceFileLoader("sbjan_check", os.path.join(os.path.dirname(ac.__file__), "sharedbox-janitor"))
        jan = importlib.util.module_from_spec(importlib.util.spec_from_loader("sbjan_check", loader))
        loader.exec_module(jan)
        rec = {"version": "1", "ts": time.time(), "results": [ac.item("node", "failed", "x")]}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(sb, "STATE_DIR", d), \
                mock.patch.object(sb, "limited_accounts", lambda cfg: {"ada": (1, {}), "bob": (2, {"status": "suspended"})}), \
                mock.patch.object(ac, "due", lambda *a: []):
            path = os.path.join(d, ac.STATE)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            sb.write_json(path, {"accounts": {"ada": rec, "bob": rec, "gone": rec}})
            jan.agent_check_pass({})
            self.assertEqual(list(sb.read_json(path)["accounts"]), ["ada"])


if __name__ == "__main__":
    unittest.main()
