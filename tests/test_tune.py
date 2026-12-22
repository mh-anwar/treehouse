"""sharedbox-tune: the shipped settings parse, every check runs without crashing (commands faked), and the
report sorts treehouse fixes from owner suggestions. Stdlib only, no root.
    python3 -m unittest discover -s tests -v"""

import glob
import importlib.machinery
import importlib.util
import os
import sys
import subprocess
import tempfile
import unittest
from unittest import mock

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

    def test_shipped_conf_lines_are_comments_or_settings(self):
        # a line that lost its "#" is read as garbage (or, worse, as a setting) on every machine
        import re
        with open(os.path.join(ROOT, "etc", "sharedbox.conf")) as f:
            for n, line in enumerate(f, 1):
                line = line.rstrip("\n")
                ok = (not line.strip() or line.lstrip().startswith("#")
                      or re.fullmatch(r"[A-Z][A-Z0-9_]*=.*", line))
                self.assertTrue(ok, f"etc/sharedbox.conf:{n}: {line!r}")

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


class KvmGroup(unittest.TestCase):
    """kvm group: what apply runs (no root: commands faked)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cmds = []
        self.saved = (tune.subprocess.run, tune.box_accounts, tune.kvm_members, tune.tune_setting)
        tune.subprocess.run = lambda cmd, **k: (self.cmds.append(cmd), tune.subprocess.CompletedProcess(cmd, 0, "", ""))[1]
        tune.box_accounts = lambda: ["owner", "friend"]
        self.setting = {}
        tune.tune_setting = lambda key, default="auto": self.setting.get(key, default)

    def tearDown(self):
        (tune.subprocess.run, tune.box_accounts, tune.kvm_members, tune.tune_setting) = self.saved

    @unittest.skipUnless(os.path.exists("/dev/kvm"), "needs /dev/kvm")
    def test_kvm_adds_only_missing_accounts(self):
        tune.kvm_members = lambda: {"owner"}
        self.assertIn("added friend", tune.apply_kvm())
        self.assertEqual(self.cmds, [["gpasswd", "-a", "friend", "kvm"]])
        self.setting["TUNE_KVM"] = "0"
        self.assertIn("off", tune.apply_kvm())

class AgentEnv(unittest.TestCase):
    def test_agent_env_half_the_cores_and_off_switch(self):
        tmp = tempfile.mkdtemp()
        with mock.patch.multiple(tune, AGENT_ENV_D=os.path.join(tmp, "a.conf"),
                                 AGENT_PROFILE=os.path.join(tmp, "a.sh"), tune_setting=lambda key, default="auto": default):
            tune.apply_agent_env()
            n = str(tune.test_workers())
            self.assertIn(f"VITEST_MAX_FORKS={n}", open(tune.AGENT_ENV_D).read())
            self.assertIn(f"export VITEST_MAX_FORKS=${{VITEST_MAX_FORKS:-{n}}}", open(tune.AGENT_PROFILE).read())
            tune.tune_setting = lambda key, default="auto": "0" if key == "TUNE_TEST_WORKERS" else default
            tune.apply_agent_env()
            self.assertFalse(os.path.exists(tune.AGENT_ENV_D))


class WiredNic(unittest.TestCase):
    """`box tune` reads what the NixOS configuration set on the wired ports (commands faked)."""

    def check(self, qdisc, gro, rings, eee):
        out = {"show": qdisc, "-k": gro, "-g": rings, "--show-eee": eee}
        run = lambda cmd, **k: tune.subprocess.CompletedProcess(  # noqa: E731
            cmd, 0, next(v for k_, v in out.items() if k_ in cmd), "")
        link = os.path.join(tempfile.mkdtemp(), "80.link")
        open(link, "w").close()
        with mock.patch.multiple(tune, NIC_LINK=link, wired_ports=lambda: ["eno1"], ethtool_bin=lambda: "ethtool",
                                 tc_bin=lambda: "tc", read=lambda p, d="": "fq"), \
                mock.patch.object(tune.subprocess, "run", run):
            return [r["ok"] for r in tune.check_nic()]

    RINGS = "Pre-set maximums:\nRX: 4096\nTX: 4096\nCurrent hardware settings:\nRX: %d\nTX: %d\n"

    def test_reports_each_untuned_setting(self):
        self.assertEqual(self.check("qdisc pfifo_fast 0: root\n", "rx-udp-gro-forwarding: off\nrx-gro-list: on\n",
                                    self.RINGS % (256, 256), "EEE status: enabled - active\n"), [False] * 3)

    def test_tuned_and_a_queue_chosen_on_purpose(self):
        self.assertEqual(self.check("qdisc cake 8001: root\n", "rx-udp-gro-forwarding: on\nrx-gro-list: off\n",
                                    self.RINGS % (4096, 4096), "EEE status: disabled\n"), [True] * 3)

    def test_silent_when_the_configuration_leaves_the_ports_alone(self):
        with mock.patch.multiple(tune, NIC_LINK="/nonexistent", ethtool_bin=lambda: "ethtool"):
            self.assertEqual(tune.check_nic(), [])


class SshReuse(unittest.TestCase):
    def test_written_for_the_other_machines_and_removed_without_any(self):
        mux = os.path.join(tempfile.mkdtemp(), "ssh_config.d", "mux.conf")
        fleet = mock.Mock(boxes=lambda conf: {"oakbox": "100.64.0.3"})
        with mock.patch.multiple(tune, SSH_MUX=mux, sb_module=lambda: fleet):
            tune.apply_ssh()
            out = subprocess.run(["ssh", "-G", "-F", mux, "100.64.0.3"], capture_output=True, text=True).stdout
            self.assertIn("controlmaster auto", out)
            self.assertIn("controlpersist 600", out)
            self.assertTrue(tune.check_ssh()[0]["ok"])
            fleet.boxes = lambda conf: {}
            tune.apply_ssh()
            self.assertFalse(os.path.exists(mux))


class AgentLayerOptimizations(unittest.TestCase):
    """Per-user Node compile cache, Intel EPB + cpuidle teo, off-peak fstrim (paths and commands faked)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = (
            tune.subprocess.run, tune.tune_setting, tune.systemd_enabled,
            tune.CACHE_ENV_D, tune.CACHE_PROFILE, tune.EPB_GLOB, tune.CPUIDLE_CUR, tune.CPUIDLE_AVAIL,
            tune.FSTRIM_DROPIN,
        )
        j = lambda n: os.path.join(self.tmp, n)  # noqa: E731
        self.setting = {}
        tune.tune_setting = lambda key, default="auto": self.setting.get(key, default)
        tune.CACHE_ENV_D, tune.CACHE_PROFILE = j("env.d/caches.conf"), j("profile.d/caches.sh")
        tune.EPB_GLOB = j("cpu/cpu*/power/energy_perf_bias")
        tune.CPUIDLE_CUR, tune.CPUIDLE_AVAIL = j("cpuidle/current_governor"), j("cpuidle/available_governors")
        tune.FSTRIM_DROPIN = j("systemd/system/fstrim.timer.d/60-sharedbox-offpeak.conf")

    def tearDown(self):
        (
            tune.subprocess.run, tune.tune_setting, tune.systemd_enabled,
            tune.CACHE_ENV_D, tune.CACHE_PROFILE, tune.EPB_GLOB, tune.CPUIDLE_CUR, tune.CPUIDLE_AVAIL,
            tune.FSTRIM_DROPIN,
        ) = self.saved

    def test_agent_caches_and_off_switch(self):
        self.assertIn("updated", tune.apply_agent_caches())
        self.assertIn("NODE_COMPILE_CACHE=${HOME}/.cache/node-compile-cache", open(tune.CACHE_ENV_D).read())
        self.assertIn("NODE_COMPILE_CACHE", open(tune.CACHE_PROFILE).read())
        self.assertTrue(tune.check_agent_caches()[0]["ok"])
        self.setting["TUNE_AGENT_CACHES"] = "0"
        tune.apply_agent_caches()
        self.assertFalse(os.path.exists(tune.CACHE_ENV_D))

    def test_cpu_latency_epb_and_teo(self):
        self.setting["TUNE_CPU_GOVERNOR"] = "performance"
        os.makedirs(os.path.join(self.tmp, "cpu/cpu0/power"))
        os.makedirs(os.path.join(self.tmp, "cpuidle"))
        epb = os.path.join(self.tmp, "cpu/cpu0/power/energy_perf_bias")
        open(epb, "w").write("6\n")
        open(tune.CPUIDLE_AVAIL, "w").write("ladder menu teo\n")
        open(tune.CPUIDLE_CUR, "w").write("menu\n")
        msg = tune.apply_cpu_latency()
        self.assertIn("EPB=0", msg)
        self.assertIn("cpuidle=teo", msg)
        self.assertEqual(open(epb).read().strip(), "0")
        self.assertEqual(open(tune.CPUIDLE_CUR).read().strip(), "teo")
        self.assertTrue(all(f["ok"] for f in tune.check_cpu_latency()))


class ThpDefrag(unittest.TestCase):
    def setUp(self):
        self.saved = (tune.THP_DEFRAG, tune.tune_setting)
        tune.THP_DEFRAG = os.path.join(tempfile.mkdtemp(), "defrag")
        tune.tune_setting = lambda key, default="auto": default

    def tearDown(self):
        tune.THP_DEFRAG, tune.tune_setting = self.saved

    def test_defer_set_once(self):
        with open(tune.THP_DEFRAG, "w") as f:
            f.write("always defer defer+madvise [madvise] never\n")
        self.assertFalse(tune.check_thp_defrag()[0]["ok"])
        self.assertIn("updated", tune.apply_thp_defrag())
        with open(tune.THP_DEFRAG) as f:
            self.assertEqual(f.read(), "defer")
        with open(tune.THP_DEFRAG, "w") as f:  # what the kernel shows afterwards
            f.write("always [defer] defer+madvise madvise never\n")
        self.assertTrue(tune.check_thp_defrag()[0]["ok"])
        self.assertNotIn("updated", tune.apply_thp_defrag())


class Revert(unittest.TestCase):
    """uninstall.sh: every file `apply` wrote goes, the PAM edit is taken back, and nothing else is touched."""
    def test_removes_only_what_apply_wrote(self):
        import shutil
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)

        def put(rel, text):
            p = os.path.join(root, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(text)
            return p
        ours = [put("ssh/sshd_config.d/60-sharedbox-sessions.conf", tune.MANAGED + ": x\n"),
                put("security/limits.d/60-sharedbox-nofile.conf", tune.MANAGED + ": x\n"),
                put("apt/preferences.d/60-sharedbox-no-snapd", "Explanation: " + tune.MANAGED[2:] + "\n")]
        theirs = [put("ssh/sshd_config.d/50-own.conf", "MaxSessions 5\n"),
                  put("sharedbox/sharedbox.conf", tune.MANAGED + "\n"),      # the owner's settings stay
                  put("systemd/network/80-sharedbox-wifi.network", "# managed by treehouse (installed as ...)\n")]
        pam = put("pam.d/sshd", "session optional pam_motd.so motd=/run/motd.dynamic noupdate\n"
                                "session optional pam_motd.so noupdate\n")
        conffile = put("default/earlyoom", tune.MANAGED + ": x\n")   # the package's own file: its default comes back
        gone = tune.revert(root, pam, installed=lambda n: n == "earlyoom")
        self.assertEqual(sorted(p for p in gone if not p.endswith(")")), sorted(ours))
        with open(conffile) as f:
            self.assertIn('EARLYOOM_ARGS="-r 3600"', f.read())
        for p in ours:
            self.assertFalse(os.path.exists(p))
        for p in theirs:
            self.assertTrue(os.path.exists(p))
        with open(pam) as f:
            self.assertEqual(f.read(), "session optional pam_motd.so motd=/run/motd.dynamic\n"
                                       "session optional pam_motd.so noupdate\n")
        self.assertEqual(tune.revert(root, pam), [])   # idempotent


class OffValues(unittest.TestCase):
    def test_false_means_off_everywhere(self):
        """TUNE_KVM=false left the setting on: every step tests "0"/"no"/"off"."""
        import sbcommon
        for raw, want in (("false", "0"), ("False", "0"), ("true", "1"), ("auto", "auto"), ("off", "off")):
            with mock.patch.object(sbcommon, "load_config", lambda *a, **k: {"TUNE_KVM": raw}):
                self.assertEqual(tune.tune_setting("TUNE_KVM"), want, raw)
        with mock.patch.object(sbcommon, "load_config", lambda *a, **k: {"TUNE_CONSOLE_BLANK": "true"}):
            self.assertEqual(tune.console_blank_minutes(), tune.CONSOLE_BLANK_MIN)   # not 1 minute


if __name__ == "__main__":
    unittest.main()
