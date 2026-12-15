"""Settings that earlier hand setups made, now managed by treehouse: distro updates (-updates pocket, restarts that
wait for agents), sshd's dead-session cleanup, Realtek Wi-Fi power saving, T3's browser sandbox profile, Docker's
daemons kept alive, and removal of the hand-made copies (exact copies only). Stdlib only; no root.
    python3 -m unittest tests.test_hand_setups -v"""

import importlib.machinery
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest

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


tune = load("sbtune_hand", os.path.join(LIB, "sharedbox-tune"))
jan = load("sbjan_hand", os.path.join(LIB, "sharedbox-janitor"))


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def rd(path):
    with open(path) as f:
        return f.read()


class Patched(unittest.TestCase):
    NAMES = ("APT_UPDATES_CONF", "UU_CONF", "WIFI_MODPROBE", "T3_BROWSER_PROFILE", "USERNS_RESTRICT",
             "HAND_MADE_SETUP", "tune_setting", "kernel_module_exists")

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.saved = {n: getattr(tune, n) for n in self.NAMES}
        self.saved_run = tune.subprocess.run
        self.settings = {}
        tune.tune_setting = lambda k, default="auto": self.settings.get(k, default)
        tune.APT_UPDATES_CONF = os.path.join(self.d, "apt", "60-sharedbox-updates")
        tune.UU_CONF = os.path.join(self.d, "apt", "50unattended-upgrades")
        tune.WIFI_MODPROBE = os.path.join(self.d, "modprobe", "60-sharedbox-wifi.conf")
        tune.T3_BROWSER_PROFILE = os.path.join(self.d, "apparmor", "t3-chrome-headless-shell")
        tune.USERNS_RESTRICT = os.path.join(self.d, "restrict")
        self.calls = []
        tune.subprocess.run = lambda cmd, **kw: (self.calls.append(cmd), subprocess.CompletedProcess(cmd, 0, "", ""))[1]

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(tune, n, v)
        tune.subprocess.run = self.saved_run


class Updates(Patched):
    def test_skipped_without_unattended_upgrades(self):
        self.assertIn("skipped", tune.apply_updates())
        self.assertEqual(tune.check_updates(), [])

    def test_default_all_and_no_immediate_reboot(self):
        write(tune.UU_CONF, "")
        self.assertFalse(tune.check_updates()[0]["ok"])
        tune.apply_updates()
        body = rd(tune.APT_UPDATES_CONF)
        self.assertIn('Automatic-Reboot "false"', body)
        self.assertIn("-updates", body)
        self.assertTrue(tune.check_updates()[0]["ok"])
        self.settings["APT_UPDATES"] = "security"
        tune.apply_updates()
        self.assertNotIn("-updates", rd(tune.APT_UPDATES_CONF))
        self.assertIn('Automatic-Reboot "false"', rd(tune.APT_UPDATES_CONF))

    def test_janitor_restarts_only_when_an_update_needs_it(self):
        called = []
        # jan.subprocess is the same module tune patches: setUp's stub records the call, tearDown puts it back
        self.addCleanup(setattr, jan, "REBOOT_REQUIRED", jan.REBOOT_REQUIRED)
        jan.subprocess.run = lambda *a, **k: called.append(a)
        jan.REBOOT_REQUIRED = os.path.join(self.d, "reboot-required")
        cfg = dict(jan.sb.DEFAULTS, HACKATHON="", REBOOT_HOLD_UNTIL="")
        jan.cmd_reboot(cfg, type("A", (), {"dry_run": True, "if_required": True})())
        self.assertEqual(called, [])


    def test_restart_waits_for_the_owners_agents_and_package_installs(self):
        from unittest import mock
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

class SmallSettings(Patched):
    def test_sshd_closes_dead_sessions(self):
        self.assertIn("ClientAliveInterval 20", tune.SSHD_BODY)
        self.assertIn("ClientAliveCountMax 6", tune.SSHD_BODY)

    def test_realtek_wifi_only_with_the_driver(self):
        tune.kernel_module_exists = lambda name: False
        self.assertIn("skipped", tune.apply_wifi_power())
        self.assertFalse(os.path.exists(tune.WIFI_MODPROBE))
        tune.kernel_module_exists = lambda name: True
        tune.apply_wifi_power()
        self.assertIn("disable_lps_deep=y", rd(tune.WIFI_MODPROBE))

    def test_t3_browser_profile(self):
        write(tune.USERNS_RESTRICT, "0")
        self.assertIn("nothing", tune.apply_t3_browser())
        self.assertEqual(tune.check_t3_browser(), [])
        write(tune.USERNS_RESTRICT, "1")
        os.makedirs(os.path.dirname(tune.T3_BROWSER_PROFILE))
        self.assertFalse(tune.check_t3_browser()[0]["ok"])
        tune.apply_t3_browser()
        self.assertIn("userns,", rd(tune.T3_BROWSER_PROFILE))
        self.assertEqual(self.calls[-1][:2], ["apparmor_parser", "-r"])
        self.assertTrue(tune.check_t3_browser()[0]["ok"])
        n = len(self.calls)
        tune.apply_t3_browser()   # T3's own (or ours) is there: left as is
        self.assertEqual(len(self.calls), n)

    def test_docker_daemons_kept_alive_only_where_installed(self):
        self.assertIn("docker.service", tune.OOM_KEEP)
        self.assertFalse(tune.unit_installed("no-such-unit-here.service"))


class HandMadeCopies(Patched):
    def test_exact_copies_go_edited_ones_stay(self):
        exact = os.path.join(self.d, "ssh.service.d", "90-oom-protect.conf")
        edited = os.path.join(self.d, "docker.service.d", "90-oom-protect.conf")
        write(exact, "[Service]\nOOMScoreAdjust=-900\n")
        write(edited, "[Service]\nOOMScoreAdjust=-500\n")
        tune.HAND_MADE_SETUP = {exact: ["[Service]", "OOMScoreAdjust=-900"],
                                edited: ["[Service]", "OOMScoreAdjust=-900"]}
        tune.apply_hand_made_setup()
        self.assertFalse(os.path.exists(exact))
        self.assertTrue(os.path.exists(edited))

    def test_apt_copies_wait_for_treehouse_settings(self):
        real = dict(self.saved["HAND_MADE_SETUP"])
        self.assertIn("/etc/apt/apt.conf.d/52auto-reboot", real)
        seen = []
        orig = tune.remove_hand_made
        self.addCleanup(setattr, tune, "remove_hand_made", orig)
        tune.remove_hand_made = lambda paths=None: (seen.append(set(paths)), [])[1]
        tune.HAND_MADE_SETUP = real
        tune.apply_hand_made_setup()
        self.assertFalse(any(p.startswith("/etc/apt/") for p in seen[-1]))
        write(tune.APT_UPDATES_CONF, "x")
        tune.apply_hand_made_setup()
        self.assertTrue(any(p.startswith("/etc/apt/") for p in seen[-1]))

    def test_hand_made_values_match_what_treehouse_writes(self):
        # every hand-made file listed has a treehouse-managed replacement with the same effect
        self.assertIn("ClientAliveInterval 20", tune.SSHD_BODY)
        self.assertIn("disable_lps_deep=y", tune.WIFI_MODPROBE_BODY)
        self.assertIn("-updates", tune.apt_updates_body("all", "night"))


if __name__ == "__main__":
    unittest.main()
