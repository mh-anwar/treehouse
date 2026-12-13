"""Nightly Rust update (sharedbox-tools rust_update): which toolchains count, who is skipped, how rustup runs.
No network and no root: accounts, /proc and subprocess are patched."""
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))
import sbtestenv  # noqa: E402,F401

LIB = Path(__file__).resolve().parents[1] / "lib"
loader = importlib.machinery.SourceFileLoader("rust_tools", str(LIB / "sharedbox-tools"))
tools = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(tools)

OUT = ("info: syncing channel updates for 'stable-x86_64-unknown-linux-gnu'\n\n"
       "  stable-x86_64-unknown-linux-gnu updated - rustc 1.100.1 (20ddd0171 2026-11-25) "
       "(from rustc 1.99.1 (58cf8f9c3 2026-10-13))\n")


class RustUpdate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.homes = {}
        for name, uid, chains in (("ann", 2001, ["stable-x86_64-unknown-linux-gnu", "1.85.0-x86_64-unknown-linux-gnu"]),
                                  ("bob", 2002, ["stable-x86_64-unknown-linux-gnu"]),
                                  ("cat", 2003, ["nightly-2026-01-01-x86_64-unknown-linux-gnu"]),
                                  ("dan", 2004, [])):
            home = os.path.join(self.tmp.name, name)
            for c in chains:
                os.makedirs(os.path.join(home, ".rustup", "toolchains", c))
            os.makedirs(home, exist_ok=True)
            self.homes[uid] = pwd.struct_passwd((name, "x", uid, uid, "", home, "/bin/bash"))
        self.events = []

    def tearDown(self):
        self.tmp.cleanup()

    def test_only_channel_toolchains_count(self):
        home = os.path.join(self.tmp.name, "x")
        for c in ("stable-x86_64-unknown-linux-gnu", "beta-x86_64-unknown-linux-gnu",
                  "nightly-x86_64-unknown-linux-gnu", "nightly-2026-01-01-x86_64-unknown-linux-gnu",
                  "1.85.0-x86_64-unknown-linux-gnu"):
            os.makedirs(os.path.join(home, ".rustup", "toolchains", c))
        self.assertEqual(tools.rust_channels(home), ["beta-x86_64-unknown-linux-gnu",
                                                     "nightly-x86_64-unknown-linux-gnu",
                                                     "stable-x86_64-unknown-linux-gnu"])
        self.assertEqual(tools.rust_channels(os.path.join(self.tmp.name, "nobody")), [])

    def run_update(self, busy):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, OUT, "")
        accounts = {p.pw_name: (uid, None) for uid, p in self.homes.items()}
        with patch.object(tools.sb, "limited_accounts", return_value=accounts), \
                patch.object(tools.pwd, "getpwuid", side_effect=lambda u: self.homes[u]), \
                patch.object(tools, "rust_busy_uids", return_value=busy), \
                patch.object(tools.shutil, "which", return_value="/usr/bin/rustup"), \
                patch.object(tools.sb, "log_event", side_effect=lambda *a, **k: self.events.append((a, k))), \
                patch.object(tools.subprocess, "run", side_effect=fake_run):
            tools.rust_update({}, False)
        return calls

    def test_runs_as_each_account_with_a_channel_and_skips_busy_ones(self):
        calls = self.run_update(busy={2002})   # bob has cargo running
        self.assertEqual(len(calls), 1)        # cat has only a pinned nightly, dan has no Rust
        self.assertEqual(calls[0][:2], ["setpriv", "--reuid=2001"])
        self.assertEqual(calls[0][-3:], ["/usr/bin/rustup", "update", "--no-self-update"])
        self.assertEqual(self.events[0][0], ("rust_updated", "ann"))
        self.assertIn("1.100.1", self.events[0][1]["toolchains"][0])


if __name__ == "__main__":
    unittest.main()
