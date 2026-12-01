"""sharedbox-tune: the shipped settings parse, every check runs without crashing (commands faked), and the
report sorts treehouse fixes from owner suggestions. Stdlib only, no root.
    python3 -m unittest discover -s tests -v"""

import glob
import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
loader = importlib.machinery.SourceFileLoader("sbtune", os.path.join(ROOT, "lib", "sharedbox-tune"))
tune = importlib.util.module_from_spec(importlib.util.spec_from_loader("sbtune", loader))
loader.exec_module(tune)


class Tune(unittest.TestCase):
    def test_shipped_files_parse_with_reasons(self):
        old, tune.SYSCTL_INSTALLED = tune.SYSCTL_INSTALLED, "/nonexistent/*.conf"
        try:
            want, files = tune.shipped_sysctls()
        finally:
            tune.SYSCTL_INSTALLED = old
        self.assertEqual(sorted(files), sorted(glob.glob(os.path.join(ROOT, "etc", "sysctl-*.conf"))))
        for k in ("net.core.rmem_max", "fs.inotify.max_user_instances", "net.ipv4.tcp_congestion_control"):
            self.assertIn(k, want)
            self.assertTrue(want[k][2], f"{k} has no comment saying why")
        self.assertEqual(want["net.ipv4.tcp_wmem"][0], "4096 65536 16777216")  # whitespace normalised

    @unittest.skipUnless(os.path.isdir("/proc/sys/net/core"), "needs a Linux /proc/sys")
    def test_every_shipped_setting_is_a_real_kernel_key(self):
        want, _ = tune.shipped_sysctls()
        missing = [k for k in want if not os.path.exists(tune.sysctl_path(k))
                   and k != "net.ipv4.tcp_congestion_control"]
        self.assertEqual(missing, [])

    def test_all_checks_run_and_are_well_formed(self):
        # commands (systemctl, tailscale, a login shell) are faked: fast, and the same on any machine
        orig = tune.subprocess.run
        tune.subprocess.run = lambda cmd, **k: tune.subprocess.CompletedProcess(cmd, 1, "", "")
        try:
            res = tune.run_checks()
        finally:
            tune.subprocess.run = orig
        self.assertTrue(res)
        for r in res:
            self.assertEqual(set(r), {"name", "ok", "now", "want", "why", "kind"})
            self.assertIn(r["kind"], ("treehouse", "owner", "account"))
            self.assertNotIn("check failed", r["now"], r)

    def test_missing_install_is_reported(self):
        old = (tune.SYSCTL_INSTALLED, tune.SYSCTL_REPO)
        tune.SYSCTL_INSTALLED = tune.SYSCTL_REPO = os.path.join(tempfile.mkdtemp(), "*.conf")
        try:
            res = tune.check_sysctls()
        finally:
            tune.SYSCTL_INSTALLED, tune.SYSCTL_REPO = old
        self.assertEqual(len(res), 1)
        self.assertFalse(res[0]["ok"])


class Swap(unittest.TestCase):
    def setUp(self):
        self.cmds, self.files = [], {"/proc/swaps": "Filename Type Size Used Priority\n",
                                     "/proc/meminfo": "MemTotal: 32000000 kB\n"}
        self.free = 150 << 30
        saved = (tune.read, tune.subprocess.run, tune.os.statvfs, tune.os.chmod, tune.tune_swap_setting,
                 tune.os.path.exists)
        self.addCleanup(self.restore, saved)
        tune.read = lambda p, d="": self.files.get(p, d)
        tune.tune_swap_setting = lambda: "auto"
        tune.os.chmod = lambda *a: None
        tune.os.path.exists = lambda p: False

        class V:
            f_bavail, f_frsize, f_blocks = self.free, 1, 217 << 30
        tune.os.statvfs = lambda p: V

        def run(cmd, **kw):
            self.cmds.append(cmd)
            out = "ext4\n" if cmd[:2] == ["stat", "-fc"] else ""
            return tune.subprocess.CompletedProcess(cmd, 0, out, "")
        tune.subprocess.run = run

    def restore(self, saved):
        (tune.read, tune.subprocess.run, tune.os.statvfs, tune.os.chmod, tune.tune_swap_setting,
         tune.os.path.exists) = saved

    def test_makes_one_when_none(self):
        msg = tune.apply_swap()
        self.assertIn("made /swap.treehouse (8 GB)", msg)
        self.assertEqual([c[0] for c in self.cmds], ["stat", "fallocate", "mkswap", "swapon"])

    def test_leaves_existing_swap_alone(self):
        self.files["/proc/swaps"] += "/swap.img file 8388604 0 -2\n"
        self.assertIn("/swap.img", tune.apply_swap())
        self.assertEqual(self.cmds, [])

    def test_off_switch_and_small_disk(self):
        tune.tune_swap_setting = lambda: "0"
        self.assertIn("off", tune.apply_swap())
        tune.tune_swap_setting = lambda: "auto"

        class Small:
            f_bavail, f_frsize, f_blocks = 10 << 30, 1, 100 << 30
        tune.os.statvfs = lambda p: Small
        self.assertIn("not enough free disk", tune.apply_swap())
        self.assertEqual(self.cmds, [])


class SpeedSettings(unittest.TestCase):
    """kvm group, CPU mitigations, open-file limits: what apply writes and runs (no root: paths and commands faked)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cmds = []
        self.saved = (tune.subprocess.run, tune.box_accounts, tune.kvm_members, tune.tune_setting, tune.GRUB_DROPIN,
                      tune.NOFILE_FILES, tune.read, tune.virt)
        tune.subprocess.run = lambda cmd, **k: (self.cmds.append(cmd), tune.subprocess.CompletedProcess(cmd, 0, "", ""))[1]
        tune.box_accounts = lambda: ["owner", "friend"]
        tune.virt = lambda: ""
        self.setting = {}
        tune.tune_setting = lambda key, default="auto": self.setting.get(key, default)
        os.makedirs(os.path.join(self.tmp, "grub.d"))
        tune.GRUB_DROPIN = os.path.join(self.tmp, "grub.d", "99-treehouse-no-mitigations.cfg")
        tune.NOFILE_FILES = {os.path.join(self.tmp, "a", "nofile.conf"): "x\n"}

    def tearDown(self):
        (tune.subprocess.run, tune.box_accounts, tune.kvm_members, tune.tune_setting, tune.GRUB_DROPIN,
         tune.NOFILE_FILES, tune.read, tune.virt) = self.saved

    @unittest.skipUnless(os.path.exists("/dev/kvm"), "needs /dev/kvm")
    def test_kvm_adds_only_missing_accounts(self):
        tune.kvm_members = lambda: {"owner"}
        self.assertIn("added friend", tune.apply_kvm())
        self.assertEqual(self.cmds, [["gpasswd", "-a", "friend", "kvm"]])
        self.setting["TUNE_KVM"] = "0"
        self.assertIn("off", tune.apply_kvm())

    def test_mitigations_dropin_written_then_removed(self):
        real_isdir = tune.os.path.isdir
        tune.os.path.isdir = lambda p: True if p == "/etc/default/grub.d" else real_isdir(p)
        try:
            self.assertIn("next restart", tune.apply_mitigations())
            body = open(tune.GRUB_DROPIN).read()
            self.assertTrue(body.startswith(tune.MANAGED))
            self.assertIn('mitigations=off"', body)
            n = len(self.cmds)
            tune.apply_mitigations()   # unchanged: no second update-grub
            self.assertEqual(len(self.cmds), n)
            self.setting["TUNE_CPU_MITIGATIONS"] = "on"
            self.assertIn("back on", tune.apply_mitigations())
            self.assertFalse(os.path.exists(tune.GRUB_DROPIN))
        finally:
            tune.os.path.isdir = real_isdir

    def test_mitigations_keeps_a_file_it_did_not_write(self):
        with open(tune.GRUB_DROPIN, "w") as f:
            f.write("# mine\n")
        self.setting["TUNE_CPU_MITIGATIONS"] = "on"
        tune.apply_mitigations()
        self.assertTrue(os.path.exists(tune.GRUB_DROPIN))

    def test_nofile_files_written_once(self):
        self.assertIn("wrote", tune.apply_nofile())
        self.assertNotIn("wrote", tune.apply_nofile())


if __name__ == "__main__":
    unittest.main()
