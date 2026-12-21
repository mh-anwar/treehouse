"""No-freeze: a frozen box restarts by itself. The checks `box tune` shows, health's restart reason and
stopped `box serve` services, and `box serve add` never pinning a service to a folder that gets deleted. Stdlib only, no root.
    python3 -m unittest tests.test_nofreeze -v"""

import importlib.machinery
import importlib.util
import json
import os
import pwd
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    argv, sys.argv = sys.argv, [os.path.basename(path)]
    try:
        loader.exec_module(mod)
    finally:
        sys.argv = argv
    return mod


tune = load("sbtune_nofreeze", os.path.join(LIB, "sharedbox-tune"))
health = load("sbhealth_nofreeze", os.path.join(LIB, "sharedbox-health"))
box = sbtestenv.load_box()

ok = subprocess.CompletedProcess


class Sysctls(unittest.TestCase):
    def test_nofreeze_settings_ship_with_reasons(self):
        old, tune.SYSCTL_INSTALLED = tune.SYSCTL_INSTALLED, "/nonexistent/*.conf"
        try:
            want, _ = tune.shipped_sysctls()
        finally:
            tune.SYSCTL_INSTALLED = old
        for k, v in (("kernel.panic", "10"), ("kernel.panic_on_oops", "1"), ("kernel.softlockup_panic", "1"),
                     ("kernel.hardlockup_panic", "1"), ("vm.swappiness", "10")):
            self.assertEqual(want[k][0], v)
            self.assertTrue(want[k][2], f"{k} has no comment saying why")
        # a slow disk stalls programs without the box being frozen: never reboot for that
        self.assertNotIn("kernel.hung_task_panic", want)


class Units(unittest.TestCase):
    def test_usec_seconds(self):
        for v, want in (("0", 0), ("", 0), ("1min", 60), ("30s", 30), ("1min 30s", 90), ("500ms", 0),
                        ("infinity", 1), ("junk", 0)):
            self.assertEqual(tune.usec_seconds(v), want, v)


class Checks(unittest.TestCase):
    def test_nofreeze_check_well_formed(self):
        orig = tune.subprocess.run
        tune.subprocess.run = lambda cmd, **k: ok(cmd, 1, "", "")
        try:
            res = tune.check_nofreeze()
        finally:
            tune.subprocess.run = orig
        names = [r["name"] for r in res]
        self.assertTrue(any("watchdog" in n for n in names))
        self.assertTrue(any("earlyoom" in n for n in names))
        for r in res:
            self.assertEqual(set(r), {"name", "ok", "now", "want", "why", "kind"})
        self.assertIn(tune.check_nofreeze, tune.CHECKS)

    def test_last_restart_reported_for_owner(self):
        d = tempfile.mkdtemp()
        old = tune.LAST_BOOT
        tune.LAST_BOOT = os.path.join(d, "last-boot.json")
        orig = tune.subprocess.run
        tune.subprocess.run = lambda cmd, **k: ok(cmd, 1, "", "")
        try:
            with open(tune.LAST_BOOT, "w") as f:
                json.dump({"reason": "watchdog", "when": "2026-11-27 03:12"}, f)
            r = [x for x in tune.check_nofreeze() if x["name"] == "last restart"]
            self.assertEqual(len(r), 1)
            self.assertFalse(r[0]["ok"])
            self.assertEqual(r[0]["kind"], "owner")
            with open(tune.LAST_BOOT, "w") as f:
                json.dump({"reason": "clean"}, f)
            self.assertFalse([x for x in tune.check_nofreeze() if x["name"] == "last restart"])
        finally:
            tune.LAST_BOOT, tune.subprocess.run = old, orig


class BootReason(unittest.TestCase):
    def test_reasons(self):
        clean = {"MESSAGE": "Journal stopped", "SYSLOG_IDENTIFIER": "systemd-journald"}
        mid = {"MESSAGE": "Accepted publickey for ada", "SYSLOG_IDENTIFIER": "sshd"}
        self.assertEqual(health.boot_reason("32", clean, []), "watchdog")   # WDIOF_CARDRESET wins
        self.assertEqual(health.boot_reason("0", mid, ["/var/lib/systemd/pstore/x/dmesg.txt"]), "panic")
        self.assertEqual(health.boot_reason("0", clean, []), "clean")
        self.assertEqual(health.boot_reason("", {"SYSLOG_IDENTIFIER": "systemd-shutdown", "MESSAGE": "x"}, []),
                         "clean")
        self.assertEqual(health.boot_reason("0", mid, []), "unclean")
        self.assertEqual(health.boot_reason("", None, []), "unknown")
        self.assertEqual(health.boot_reason("junk", mid, []), "unclean")


def base_g(**kw):
    g = {"disk_free_pct": 50, "disk_free": 1, "failed_units": [], "oom": [], "disk_errors": [], "smart": {},
         "temp": None, "samples": 10, "stopped_services": [], "last_boot": {}}
    g.update(kw)
    return g


class HealthProblems(unittest.TestCase):
    def test_treehouse_units_and_box_services_are_urgent(self):
        g = base_g(failed_units=["sharedbox-janitor.service", "cups.service"],
                   stopped_services=[{"user": "ada", "name": "agent-guard", "folder_gone": True,
                                      "why": "its folder /home/ada/.t3/worktrees/x no longer exists"}])
        p = health.problems(sbtestenv_cfg(), g, [])
        red = [m for l, m in p if l == "red"]
        self.assertTrue(any("sharedbox-janitor" in m for m in red))
        self.assertTrue(any("agent-guard" in m and "box serve rm" in m for m in red))
        self.assertIn(("yellow", "failed services: cups.service"), p)

    def test_restart_by_itself_alerts_for_two_days(self):
        lb = {"reason": "watchdog", "when": "2026-11-27 03:12", "boot_ts": time.time() - 3600}
        red = [m for l, m in health.problems(sbtestenv_cfg(), base_g(last_boot=lb), []) if l == "red"]
        self.assertTrue(any("restarted by itself at 2026-11-27 03:12" in m for m in red))
        for reason, ts in (("clean", time.time()), ("watchdog", time.time() - 3 * 86400)):
            lb = {"reason": reason, "when": "x", "boot_ts": ts}
            self.assertFalse([m for _, m in health.problems(sbtestenv_cfg(), base_g(last_boot=lb), [])
                              if "restarted by itself" in m])
        self.assertTrue(all(any(k in m for k in health.REMIND_WEEKLY) for m in red if "restarted" in m))

    def test_stopped_box_services_from_unit_files(self):
        home = tempfile.mkdtemp()
        udir = os.path.join(home, ".config", "systemd", "user")
        os.makedirs(os.path.join(udir, "default.target.wants"))
        live = os.path.join(home, "proj")
        os.makedirs(live)
        units = {"sb-gone.service": os.path.join(home, ".t3", "worktrees", "deleted"),
                 "sb-ok.service": live, "sb-optional.service": "-" + os.path.join(home, "nope"),
                 "sb-gone-disabled.service": os.path.join(home, "also-deleted"), "sb-t3.service": "/nowhere"}
        for fn, wd in units.items():
            with open(os.path.join(udir, fn), "w") as f:
                f.write(f"[Service]\nWorkingDirectory={wd}\nExecStart=/bin/true\n")
            if fn != "sb-gone-disabled.service":
                os.symlink(os.path.join(udir, fn), os.path.join(udir, "default.target.wants", fn))
        me = pwd.struct_passwd(("friend", "x", 1500, 1500, "", home, "/bin/bash"))
        saved = (health.pwd.getpwall, health.run)
        try:
            health.pwd.getpwall = lambda: [me]
            health.run = lambda cmd, timeout=60: ""
            out = health.stopped_box_services()
        finally:
            health.pwd.getpwall, health.run = saved
        self.assertEqual([(x["user"], x["name"], x["folder_gone"]) for x in out], [("friend", "gone", True)])


def sbtestenv_cfg():
    return health.sb.load_config()


class ServeWorkdir(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="sbhome-")
        self.old = box.HOME
        box.HOME = self.home
        self.wt = os.path.join(self.home, ".t3", "worktrees", "proj", "t3-abc")
        os.makedirs(self.wt)
        self.keep = os.path.join(self.home, "keep", "boxcap")
        os.makedirs(self.keep)
        open(os.path.join(self.keep, "agent-guard"), "w").close()
        open(os.path.join(self.wt, "app.py"), "w").close()

    def tearDown(self):
        box.HOME = self.old

    def test_project_folder_kept(self):
        proj = os.path.join(self.home, "proj")
        self.assertEqual(box.serve_workdir(proj, ["/usr/bin/python3", "app.py"]), (proj, ""))

    def test_worktree_runs_from_command_folder_or_home(self):
        wd, note = box.serve_workdir(self.wt, [os.path.join(self.keep, "agent-guard")])
        self.assertEqual(wd, self.keep)
        self.assertIn("temporary folder", note)
        wd, _ = box.serve_workdir(self.wt, ["/usr/bin/sleep", "infinity"])
        self.assertEqual(wd, self.home)
        wd, _ = box.serve_workdir("/tmp", ["/usr/bin/python3", "-m", "http.server"])
        self.assertEqual(wd, self.home)

    def test_code_inside_the_worktree_is_refused(self):
        wd, err = box.serve_workdir(self.wt, ["/usr/bin/python3", "app.py"])
        self.assertIsNone(wd)
        self.assertIn("app.py", err)
        wd, err = box.serve_workdir(self.wt, [os.path.join(self.wt, "run.sh")])
        self.assertIsNone(wd)
        self.assertIn("temporary folder", err)

    def test_broken_services_found(self):
        udir = os.path.join(self.home, ".config", "systemd", "user")
        os.makedirs(udir)
        old = box.UNIT_DIR
        box.UNIT_DIR = udir
        try:
            for n, wd in (("dead", os.path.join(self.home, "gone")), ("fine", self.keep)):
                with open(os.path.join(udir, f"sb-{n}.service"), "w") as f:
                    f.write(f"[Service]\nWorkingDirectory={wd}\n")
            self.assertEqual([x["name"] for x in box.broken_services()], ["dead"])
        finally:
            box.UNIT_DIR = old


if __name__ == "__main__":
    unittest.main()
