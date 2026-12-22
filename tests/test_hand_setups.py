"""The planned restart: only when an update needs it, never under a working agent or a package install, and never cut
short by systemd. Stdlib only; no root.
    python3 -m unittest tests.test_hand_setups -v"""

import importlib.machinery
import importlib.util
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    argv, sys.argv = sys.argv, [path]
    loader.exec_module(mod)
    sys.argv = argv
    return mod


jan = load("sbjan_hand", os.path.join(LIB, "sharedbox-janitor"))


class PlannedRestart(unittest.TestCase):
    def test_janitor_restarts_only_when_an_update_needs_it(self):
        called = []
        self.addCleanup(setattr, jan.subprocess, "run", jan.subprocess.run)
        jan.subprocess.run = lambda *a, **k: called.append(a)
        cfg = dict(jan.sb.DEFAULTS, HACKATHON="", REBOOT_HOLD_UNTIL="")
        args = type("A", (), {"dry_run": False, "if_required": True})()
        with mock.patch.object(jan.distro, "nixos_reboot_required", lambda: None):
            jan.cmd_reboot(cfg, args)
        self.assertEqual(called, [])
        # a new kernel is waiting, and an agent works through the whole wait: not tonight
        events = []
        with mock.patch.object(jan.distro, "nixos_reboot_required", lambda: 0.1), \
                mock.patch.object(jan, "REBOOT_WAIT_MAX", 0), mock.patch.object(jan.sb, "pkg_busy", lambda: False), \
                mock.patch.object(jan.sb, "limited_accounts", lambda c: {"ada": (1000, None)}), \
                mock.patch.object(jan.sb, "busy_agents", lambda uids, seconds=0: {9: (1000, "claude")}), \
                mock.patch.object(jan.sb, "log_event", lambda *a, **k: events.append((a[0], k.get("why")))):
            jan.cmd_reboot(cfg, args)
        self.assertEqual((called, events), ([], [("reboot_skipped", "agents are still working")]))

    def test_restart_waits_for_the_owners_agents_and_package_installs(self):
        events, out = [], []
        cfg = dict(jan.sb.DEFAULTS, HACKATHON="", REBOOT_HOLD_UNTIL="")
        dry = type("A", (), {"dry_run": True, "if_required": False})()
        with mock.patch.object(jan.sb, "limited_accounts", lambda c: {"owner": (1000, None), "amy": (2001, {})}), \
                mock.patch.object(jan.sb, "busy_agents", lambda uids, seconds=0: {9: (1000, "claude")}), \
                mock.patch.object(jan.sb, "pkg_busy", lambda: False), \
                mock.patch.object(jan.sb, "log_event", lambda *a, **k: events.append((a, k))), \
                mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            jan.cmd_reboot(cfg, dry)
        self.assertEqual(events[0][1].get("users"), ["owner"])     # the owner isn't a friend, and still counts
        out.clear()
        with mock.patch.object(jan.sb, "limited_accounts", lambda c: {"owner": (1000, None)}), \
                mock.patch.object(jan.sb, "busy_agents", lambda uids, seconds=0: {}), \
                mock.patch.object(jan.sb, "pkg_busy", lambda: True), \
                mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            jan.cmd_reboot(cfg, dry)
        self.assertTrue(any("package install" in o for o in out))

    def test_reboot_units_outlast_the_longest_wait(self):
        # systemd must not kill the wait (agents, then a package install) just before it would reboot
        import re
        longest = jan.REBOOT_WAIT_MAX + jan.PKG_WAIT_MAX
        for unit in ("sharedbox-reboot.service", "sharedbox-update-reboot.service"):
            body = open(os.path.join(ROOT, "systemd", unit)).read()
            h, m = re.search(r"^TimeoutStartSec=(\d+)h(?:(\d+)min)?$", body, re.M).groups()
            self.assertGreaterEqual(int(h) * 3600 + int(m or 0) * 60, longest + 15 * 60, unit)


if __name__ == "__main__":
    unittest.main()
