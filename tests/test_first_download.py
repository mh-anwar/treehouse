"""The first download of the coding agents: a failed step leaves a note, so treehouse-tools-first.service tries again
(nix/parts/core.nix); a complete one removes it. Also where an account's own programs are found."""
import argparse
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import sbtestenv  # noqa: E402,F401

ROOT = Path(__file__).resolve().parents[1]
loader = importlib.machinery.SourceFileLoader("first_tools", str(ROOT / "lib" / "sharedbox-tools"))
tools = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(tools)
CFG = {"TOOLS_UV": "0", "TOOLS_GH": "0", "TOOLS_MODERN": "0"}


class Retry(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.note, self.done = os.path.join(d.name, "tools-retry"), os.path.join(d.name, "tools.json")
        self.uv_install = mock.Mock()
        quiet = {"node_major": lambda c: "", "go_line": lambda c: "", "t3_policy": lambda c, d: None, "versions": dict,
                 "agent_status": dict, "npm_extras_install": lambda d: None, "rest_server_wanted": lambda c: False,
                 "uv_install": self.uv_install,
                 "account_kinds": lambda c: [], "vuln_scan": lambda c: "", "TOOLS_RETRY": self.note, "TOOLS_JSON": self.done}
        for k, v in quiet.items():
            p = mock.patch.object(tools, k, v)
            p.start()
            self.addCleanup(p.stop)
        for k, v in {"modern_tools_on": lambda c: False, "log_event": lambda *a, **k: None}.items():
            p = mock.patch.object(tools.sb, k, v)
            p.start()
            self.addCleanup(p.stop)

    def run_it(self, fn, fails, cfg=CFG, uv_path=None):
        def sync(cfg, dry, errors):
            errors += ["claude: no network"] if fails else []
        with mock.patch.object(tools, "sync_agents", sync), mock.patch.object(tools.shutil, "which", return_value=uv_path):
            try:
                fn(cfg, argparse.Namespace(dry_run=False))
                return 0
            except SystemExit as e:
                return e.code

    def test_uv_install_and_nightly_update(self):
        for setting, path, install, update in (
            ("0", None, False, False),
            ("0", "/usr/local/bin/uv", False, False),
            ("1", None, True, False),
            ("1", "/usr/local/bin/uv", False, True),
            ("1", "/usr/bin/uv", False, False),
        ):
            for fn, expected in ((tools.cmd_install, install), (tools.cmd_update, update)):
                with self.subTest(command=fn.__name__, setting=setting, path=path):
                    self.uv_install.reset_mock()
                    self.assertEqual(self.run_it(fn, False, {**CFG, "TOOLS_UV": setting}, path), 0)
                    if expected:
                        self.uv_install.assert_called_once_with(False)
                    else:
                        self.uv_install.assert_not_called()

    def test_failed_then_complete(self):
        self.assertEqual(self.run_it(tools.cmd_install, True), 1)
        self.assertTrue(os.path.exists(self.note))
        last = tools.sb.read_json(self.done, {})["last_update"]
        self.assertEqual((last["ok"], last["errors"]), (False, ["claude: no network"]))   # the dashboard and health see it
        self.assertEqual(self.run_it(tools.cmd_install, False), 0)
        self.assertFalse(os.path.exists(self.note))
        self.assertTrue(tools.sb.read_json(self.done, {})["last_update"]["ok"])

    def test_the_nightly_update_can_finish_the_job_but_never_starts_it(self):
        self.run_it(tools.cmd_update, True)
        self.assertFalse(os.path.exists(self.note))
        self.run_it(tools.cmd_install, True)
        self.run_it(tools.cmd_update, True)
        self.assertTrue(os.path.exists(self.note))
        self.run_it(tools.cmd_update, False)
        self.assertFalse(os.path.exists(self.note))

    def test_the_service_reads_the_same_file(self):
        unit = (ROOT / "nix/parts/core.nix").read_text().split("treehouse-tools-first = {")[1].split("\n      };")[0]
        self.assertIn('"|/var/lib/sharedbox/tools-retry"', unit)
        self.assertIn('Restart = "on-failure"', unit)


class OwnPrograms(unittest.TestCase):
    def test_go_and_cargo_programs_are_found_last(self):
        path = sbtestenv.load_box().user_env()["PATH"].split(":")
        self.assertEqual([p.split("/", 3)[-1] for p in path[-2:]], [os.path.expanduser("~/go/bin").split("/", 3)[-1],
                                                                 os.path.expanduser("~/.cargo/bin").split("/", 3)[-1]])


if __name__ == "__main__":
    unittest.main()
