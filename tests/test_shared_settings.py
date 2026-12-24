"""Shared settings stay the same on every linked machine (lib/sbfed.py SHARED_SETTINGS, fed_settings in lib/sbadminsync.py)."""
import os
import re
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import sbtestenv  # noqa: E402,F401
sys.path.insert(0, os.path.join(ROOT, "lib"))
import sbadminsync as sync  # noqa: E402
import sbcommon as sb  # noqa: E402
import sbfed  # noqa: E402

TEMPLATE = os.path.join(ROOT, "etc", "sharedbox.conf")


class Drift(unittest.TestCase):
    def test_only_shared_keys_with_safe_values_travel(self):
        got = sbfed.clean_settings({"TASKS_MAX": 8192, "JOIN_MODE": "open\nADMIN_USERS=eve", "ADMIN_USERS": "eve", "NOTIFY": None})
        self.assertEqual(got, {"TASKS_MAX": "8192"})
        doc = {r: sbfed.build_roster("birchbox", r, {}, 1, 1, settings={"TASKS_MAX": "1", "BOXES": "x"}) for r in ("primary", "secondary")}
        self.assertEqual(doc["primary"]["settings"], {"TASKS_MAX": "1"})
        self.assertNotIn("settings", doc["secondary"])

    def test_what_differs(self):
        mine = {"TASKS_MAX": "2048", "BACKUP_AUTO": "", "AUTO_UPDATE": "1", "JOIN_MODE": "open"}
        main = {"TASKS_MAX": "8192", "BACKUP_AUTO": "off", "AUTO_UPDATE": "yes", "JOIN_MODE": "closed"}
        self.assertEqual(sbfed.settings_drift(mine, main), {"TASKS_MAX": ["2048", "8192"], "JOIN_MODE": ["open", "closed"]})
        self.assertEqual(sbfed.settings_drift(mine, main, "TASKS_MAX, JOIN_MODE"), {})

    def test_the_cpu_protections_are_the_running_ones(self):
        cfg = {"TUNE_CPU_MITIGATIONS": "off"}
        self.assertEqual(sbfed.shared_settings(cfg, "quiet")["TUNE_CPU_MITIGATIONS"], "auto")
        self.assertEqual(sbfed.shared_settings({}, "a mitigations=off b")["TUNE_CPU_MITIGATIONS"], "off")

    def test_every_shared_setting_exists(self):
        known = set(sb.DEFAULTS) | set(re.findall(r"^#?([A-Z][A-Z0-9_]*)=", open(TEMPLATE).read(), re.M))
        self.assertEqual(set(sbfed.SHARED_SETTINGS) - known - set(sbfed.NIX_ONLY), set())


class Followed(unittest.TestCase):
    """A machine with the template's settings meets a main machine with customized ones."""

    def follow(self, extra="", age=0):
        with tempfile.TemporaryDirectory() as d:
            conf, drift = os.path.join(d, "sharedbox.conf"), os.path.join(d, "drift.json")
            with open(TEMPLATE) as f, open(conf, "w") as out:
                out.write(f.read() + "\nBOX_ROLE=secondary\n" + extra)
            mine = sb.load_config(conf)
            theirs = {**sbfed.shared_settings(mine, "mitigations=off"), "TASKS_MAX": "8192", "PROBLEM_AGENT": "on", "BACKUP_AUTO": ""}
            now = time.time()
            doc = {"box": "birchbox", "ts": int(now - age), "settings": theirs}
            real = sb.set_config
            with mock.patch.object(sync, "FED_DRIFT", drift), mock.patch.object(sync, "run") as run, \
                    mock.patch.object(sb, "set_config", side_effect=lambda u: real(u, conf)), mock.patch.object(sb, "log_event"), \
                    mock.patch.object(sbfed, "open", mock.mock_open(read_data="quiet"), create=True), mock.patch("builtins.print"):
                sync.fed_settings(mine, {}, doc, now)
                lines = sync.drift_lines()
            after = sb.load_config(conf)
            return {k: after[k] for k in ("TASKS_MAX", "PROBLEM_AGENT", "BACKUP_AUTO")}, lines, run.call_count

    def test_on_takes_them_over(self):
        got, lines, applied = self.follow("SHARE_SETTINGS=on\n")
        self.assertEqual((got, applied), ({"TASKS_MAX": "8192", "PROBLEM_AGENT": "on", "BACKUP_AUTO": ""}, 1))
        self.assertEqual(len(lines), 1)     # the CPU protections need a restart: said, not done
        self.assertIn("cpuMitigations", lines[0])

    def test_report_changes_nothing_and_says_so(self):
        got, lines, applied = self.follow()
        self.assertEqual((got["TASKS_MAX"], applied, len(lines)), ("2048", 0, 4))

    def test_kept_off_and_stale(self):
        got, _, _ = self.follow('SHARE_SETTINGS=on\nSETTINGS_OWN="TASKS_MAX"\n')
        self.assertEqual((got["TASKS_MAX"], got["PROBLEM_AGENT"]), ("2048", "on"))
        for kw in ({"extra": "SHARE_SETTINGS=off\n"}, {"extra": "SHARE_SETTINGS=on\n", "age": 3 * 86400}):
            got, lines, applied = self.follow(**kw)
            self.assertEqual((got["TASKS_MAX"], lines, applied), ("2048", [], 0))


if __name__ == "__main__":
    unittest.main()
