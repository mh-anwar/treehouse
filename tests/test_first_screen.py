"""What a machine says on its own screen (lib/sbconsole.py, lib/treehouse-screen): one fixed code per state, decided from facts,
nothing private, and never "ready" while something is missing."""
import importlib.machinery
import importlib.util
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import sbconsole  # noqa: E402


def load():
    loader = importlib.machinery.SourceFileLoader("treehouse_screen", os.path.join(ROOT, "lib", "treehouse-screen"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("treehouse_screen", loader))
    loader.exec_module(mod)
    return mod


screen = load()
READY = {"setup": "done", "tools": "done", "tools_there": True, "missing": [], "incomplete": False, "tailscale": "Running", "link": "",
         "online": True, "dashboard": True, "uptime": 300, "ready_before": False, "restart": {}, "restart_why": "", "old_version": False,
         "machine": "oakbox", "port": "8090"}


class Decided(unittest.TestCase):
    def test_every_state_from_its_facts(self):
        out = {"tailscale": "NeedsLogin", "dashboard": False}
        for change, code in (
                ({}, "TH-60"),
                ({"setup": "running", **out}, "TH-50"), ({"setup": "waiting"}, "TH-50"), ({"setup": "failed"}, "TH-70"),
                ({**out, "online": False}, "TH-53"), ({**out, "link": "https://login.tailscale.com/a/1"}, "TH-52"), (out, "TH-50"),
                ({**out, "ready_before": True}, "TH-56"),
                ({"dashboard": False}, "TH-50"), ({"dashboard": False, "uptime": 3000}, "TH-71"),
                ({"tools": "running", "tools_there": False}, "TH-51"), ({"tools": "waiting", "tools_there": False}, "TH-51"),
                ({"tools": "waiting"}, "TH-60"),                    # a later start: the first download isn't run again
                ({"old_version": True}, "TH-62"), ({"restart": {"why": "health-gate"}}, "TH-54")):
            self.assertEqual(screen.decide({**READY, **change})[0], code, change)

    def test_ready_never_hides_what_is_missing(self):
        for change in ({"tools": "retry", "incomplete": True}, {"missing": ["codex"]}, {"tools": "failed", "tools_there": False},
                       {"tools": "waiting", "incomplete": True}):
            code, data, steps = screen.decide({**READY, **change})
            self.assertEqual((code, dict(steps)["Coding agents"]), ("TH-61", "missing"), change)
        self.assertIn("by itself", screen.decide({**READY, "tools": "retry", "incomplete": True})[1]["again"])
        self.assertEqual(screen.decide({**READY, "tools": "failed"})[0], "TH-60")    # a later update has it all
        self.assertEqual(screen.missing_tools({"agents": {"@openai/codex": {"current": None}, "t3": {"current": "1.0.0"}}}), ["codex"])

    def test_a_restart_says_why_first(self):
        for f, words in (({"restart": {"why": "net-guard"}}, "network"), ({"restart": {"at": 1.8e9}, "restart_why": "updates"}, "update"),
                         ({"restart": {"at": 1.8e9}, "restart_why": "scheduled"}, "regular"), ({"restart": {"at": 1.8e9}}, "planned")):
            code, data, _steps = screen.decide({**READY, **f})
            self.assertEqual(code, "TH-54")
            self.assertIn(words, sbconsole.render(sbconsole.make(code, data=data)))


class Shown(unittest.TestCase):
    def test_every_code_fits_a_small_screen(self):
        for code, (where, kind, _t, _text, agent) in sbconsole.CODES.items():
            drives = {"drives": ["SATA, 500 GB, Some Long Model Name, serial number ending in 1234: Windows files"] * 4} if where == sbconsole.STICK else {}
            text = sbconsole.render(sbconsole.make(code, "SATA, 500 GB, X", drives, steps=[(str(i), "next") for i in range(5)]), colour=False)
            self.assertLessEqual(len(text.splitlines()), 25, code)
            self.assertLessEqual(max(map(len, text.splitlines())), 80, code)
            self.assertIn(code, text)
            self.assertIn(sbconsole.KINDS[kind][0], text)
            self.assertTrue(agent, code)
            self.assertNotIn("{", text)

    def test_the_code_to_scan_fits_too(self):
        st = sbconsole.make("TH-52", data={"link": "https://login.tailscale.com/a/1234567890abc"}, steps=[(str(i), "next") for i in range(5)])
        self.assertLessEqual(len(sbconsole.render(st, "x" * 33 + "\n" + ("x" * 33 + "\n") * 16).splitlines()), 23)

    def test_only_what_the_table_names_is_shown(self):
        st = sbconsole.make("TH-36", "SATA, 500 GB, X", {"password": "hunter2", "ssid": "Home net"})
        self.assertNotIn("hunter2", sbconsole.render(st) + sbconsole.render({**st, "code": "TH-60"}))
        self.assertNotIn("\033[2J", sbconsole.render(sbconsole.make("TH-61", data={"missing": "a\033[2Jb"}), colour=False))

    def test_erased_or_not_is_always_said_on_the_stick(self):
        self.assertIn("Nothing has been erased", sbconsole.render(sbconsole.make("TH-31")))
        self.assertIn("ERASED: SATA, 500 GB", sbconsole.render(sbconsole.make("TH-36", "SATA, 500 GB, X")))

    def test_the_document_is_the_table(self):
        with open(os.path.join(ROOT, "docs", "screen-codes.md")) as f:
            self.assertEqual(f.read(), sbconsole.document(), "run python3 tests/screen_codes_doc.py")

    def test_the_installer_only_shows_known_codes(self):
        for path in ("nix/tools/treehouse-install", "lib/treehouse-screen"):
            with open(os.path.join(ROOT, path)) as f:
                used = set(re.findall(r"TH-\d\d", f.read()))
            self.assertLessEqual(used, set(sbconsole.CODES), path)


if __name__ == "__main__":
    unittest.main()
