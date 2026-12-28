"""Idle overhead of treehouse's own timers: the fleet modules build their urllib opener at the first request, not at
import; the Wi-Fi standby check is skipped where there is no Wi-Fi radio; treehouse-convert's promote and undo end
the restart hold prepare set for the move."""
from importlib.machinery import SourceFileLoader
import importlib
import importlib.util
from pathlib import Path
import re
import subprocess
import os
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
sys.path.insert(0, str(ROOT / "lib"))


class LazyOpenerTest(unittest.TestCase):
    MODULES = ("sbfed", "sbmulti", "sbpower")

    def test_import_builds_no_opener_and_first_open_builds_one(self):
        real = urllib.request.build_opener
        for name in self.MODULES:
            with self.subTest(module=name):
                built = []

                def counting(*handlers):
                    built.append(handlers)
                    return real(*handlers)

                with patch.object(urllib.request, "build_opener", counting):
                    sys.modules.pop(name, None)
                    mod = importlib.import_module(name)
                    mod._DirectOpener._opener = None
                    self.assertEqual(built, [], f"{name} built an opener at import")
                    # a request to a closed local port: the opener is built (once), the request itself fails
                    for _ in range(2):
                        with self.assertRaises(OSError):
                            mod._OPENER.open("http://127.0.0.1:9/", timeout=1)
                    self.assertEqual(len(built), 1)
                    # still straight to the address: no proxy from the environment
                    self.assertTrue(any(isinstance(h, urllib.request.ProxyHandler) and h.proxies == {}
                                        for h in built[0]))
                mod._DirectOpener._opener = None


class WifiGuardConditionTest(unittest.TestCase):
    def condition(self):
        unit = (ROOT / "systemd" / "sharedbox-wifi-guard.service").read_text()
        cmd = re.search(r"^ExecCondition=/bin/sh -c '(.*)'$", unit, re.M).group(1)
        return cmd.replace("$$", "$")   # systemd's escape for a literal $

    def run_in(self, sysclass):
        cmd = self.condition().replace("/sys/class", str(sysclass))
        return subprocess.run(["sh", "-c", cmd]).returncode

    def test_skipped_only_without_any_wifi_radio(self):
        with tempfile.TemporaryDirectory() as d:
            c = Path(d)
            (c / "ieee80211").mkdir()
            (c / "rfkill" / "rfkill0").mkdir(parents=True)
            (c / "rfkill" / "rfkill0" / "type").write_text("bluetooth\n")
            self.assertEqual(self.run_in(c), 1, "a machine without Wi-Fi runs the check")
            (c / "rfkill" / "rfkill1").mkdir()
            (c / "rfkill" / "rfkill1" / "type").write_text("wlan\n")
            self.assertEqual(self.run_in(c), 0, "a wlan rfkill switch (radio blocked, no phy) skips the check")
            (c / "rfkill" / "rfkill1" / "type").write_text("bluetooth\n")
            (c / "ieee80211" / "phy0").mkdir()
            self.assertEqual(self.run_in(c), 0, "a Wi-Fi phy skips the check")


class EndMoveHoldTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        loader = SourceFileLoader("treehouse_convert", str(ROOT / "nix" / "tools" / "treehouse-convert"))
        cls.conv = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(cls.conv)

    def test_promote_and_undo_end_the_hold(self):
        for action, target in (("promote", "promote"), ("undo", "undo")):
            with self.subTest(action=action), \
                    patch.object(sys, "argv", ["treehouse-convert", action]), \
                    patch.object(self.conv, target, return_value=0) as fn, \
                    patch.object(self.conv, "old_system_gone", return_value=False), \
                    patch.object(self.conv, "read_text", return_value=""), \
                    patch.object(self.conv, "end_move_hold") as hold:
                self.assertEqual(self.conv.main(), 0)
                fn.assert_called_once()
                hold.assert_called_once()

    def test_a_failed_promote_keeps_the_hold(self):
        with patch.object(sys, "argv", ["treehouse-convert", "promote"]), \
                patch.object(self.conv, "promote", side_effect=SystemExit(1)), \
                patch.object(self.conv, "end_move_hold") as hold:
            with self.assertRaises(SystemExit):
                self.conv.main()
            hold.assert_not_called()

    def test_hold_cleared_through_sbcommon(self):
        with patch.object(self.conv, "sh", return_value=subprocess.CompletedProcess([], 0, "", "")) as sh, \
                patch.object(self.conv, "say"):
            self.conv.end_move_hold()
        code = sh.call_args[0][0][-1]
        self.assertIn("'REBOOT_HOLD_UNTIL': ''", code)
        self.assertIn("reboot_hold_reconcile", code)


if __name__ == "__main__":
    unittest.main()
