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
    """Wired NIC tuning (paths and commands faked)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cmds = []
        self.saved = (
            tune.subprocess.run, tune.tune_setting, tune.virt, tune.read,
            tune.NIC_RULE, tune.wired_ports, tune.ethtool_bin,
        )
        j = lambda n: os.path.join(self.tmp, n)  # noqa: E731
        self.setting = {}
        tune.tune_setting = lambda key, default="auto": self.setting.get(key, default)
        tune.virt = lambda: ""
        tune.NIC_RULE = j("udev/90-sharedbox-nic.rules")
        tune.subprocess.run = lambda cmd, **k: (self.cmds.append(cmd), tune.subprocess.CompletedProcess(cmd, 0, "", ""))[1]

    def tearDown(self):
        (
            tune.subprocess.run, tune.tune_setting, tune.virt, tune.read,
            tune.NIC_RULE, tune.wired_ports, tune.ethtool_bin,
        ) = self.saved

    def test_nic_live_and_full_tuning(self):
        tune.wired_ports = lambda: ["eno1"]
        tune.ethtool_bin = lambda: "/usr/sbin/ethtool"
        real_exists = tune.os.path.exists
        tune.os.path.exists = lambda p: True if p == "/sys/class/net/eno1/device" else real_exists(p)
        try:
            def fake_run(cmd, **k):
                self.cmds.append(cmd)
                if cmd[1] == "-k":
                    return tune.subprocess.CompletedProcess(cmd, 0, "rx-udp-gro-forwarding: off\nrx-gro-list: on\n", "")
                if cmd[1] == "-g":
                    return tune.subprocess.CompletedProcess(
                        cmd, 0, "Pre-set maximums:\nRX: 4096\nTX: 4096\nCurrent hardware settings:\nRX: 256\nTX: 256\n", ""
                    )
                if cmd[1] == "--show-eee":
                    return tune.subprocess.CompletedProcess(cmd, 0, "EEE status: enabled - active\n", "")
                return tune.subprocess.CompletedProcess(cmd, 0, "", "")

            tune.subprocess.run = fake_run
            self.assertIn("udp-gro-forwarding", tune.tune_nic_iface("eno1"))
            # Live apply must NOT touch rings or EEE (no link drop)
            self.assertFalse(any(c[1] in ("-G", "--set-eee") for c in self.cmds if len(c) > 1))

            done = tune.tune_nic_iface("eno1", live_only=False)
            self.assertIn("rings=4096/4096", done)
            self.assertIn("eee=off", done)
        finally:
            tune.os.path.exists = real_exists


    def test_nic_stale_queue_replaced_with_default(self):
        tune.wired_ports = lambda: ["eno1"]
        tune.ethtool_bin = lambda: "/usr/sbin/ethtool"
        real_exists, real_read, real_tc = tune.os.path.exists, tune.read, tune.tc_bin
        tune.os.path.exists = lambda p: True if p == "/sys/class/net/eno1/device" else real_exists(p)
        tune.read = lambda p, d="": "fq" if p == "/proc/sys/net/core/default_qdisc" else real_read(p, d)
        tune.tc_bin = lambda: "/usr/sbin/tc"
        qdisc = {"eno1": "qdisc pfifo_fast 0: root refcnt 2 bands 3\n"}
        try:
            def fake_run(cmd, **k):
                self.cmds.append(cmd)
                if cmd[1:3] == ["qdisc", "show"]:
                    return tune.subprocess.CompletedProcess(cmd, 0, qdisc["eno1"], "")
                if cmd[1:3] == ["qdisc", "replace"]:
                    qdisc["eno1"] = "qdisc fq 8001: root refcnt 2\n"
                return tune.subprocess.CompletedProcess(cmd, 0, "", "")

            tune.subprocess.run = fake_run
            q = next(r for r in tune.check_nic() if "queue" in r["name"])
            self.assertFalse(q["ok"])
            self.assertIn("queue=fq", tune.tune_nic_iface("eno1"))
            self.assertIn(["/usr/sbin/tc", "qdisc", "replace", "dev", "eno1", "root", "fq"], self.cmds)
            self.assertTrue(next(r for r in tune.check_nic() if "queue" in r["name"])["ok"])
            # a queue someone chose on purpose is left alone
            qdisc["eno1"] = "qdisc cake 8001: root refcnt 2\n"
            self.cmds.clear()
            tune.tune_nic_iface("eno1")
            self.assertFalse(any(c[1:3] == ["qdisc", "replace"] for c in self.cmds))
        finally:
            tune.os.path.exists, tune.read, tune.tc_bin = real_exists, real_read, real_tc


class AgentLayerOptimizations(unittest.TestCase):
    """Per-user Node compile cache, Intel EPB + cpuidle teo, rootless Docker pasta,
    off-peak fstrim (paths and commands faked)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = (
            tune.subprocess.run, tune.tune_setting, tune.systemd_enabled,
            tune.CACHE_ENV_D, tune.CACHE_PROFILE, tune.EPB_GLOB, tune.CPUIDLE_CUR, tune.CPUIDLE_AVAIL,
            tune.DOCKER_PASTA_DROPIN, tune.PASTA_BIN, tune.DOCKER_ROOTLESS_BIN,
            tune.FSTRIM_DROPIN,
        )
        j = lambda n: os.path.join(self.tmp, n)  # noqa: E731
        self.setting = {}
        tune.tune_setting = lambda key, default="auto": self.setting.get(key, default)
        tune.CACHE_ENV_D, tune.CACHE_PROFILE = j("env.d/caches.conf"), j("profile.d/caches.sh")
        tune.EPB_GLOB = j("cpu/cpu*/power/energy_perf_bias")
        tune.CPUIDLE_CUR, tune.CPUIDLE_AVAIL = j("cpuidle/current_governor"), j("cpuidle/available_governors")
        tune.DOCKER_PASTA_DROPIN = j("systemd/user/docker.service.d/60-sharedbox-pasta.conf")
        tune.PASTA_BIN, tune.DOCKER_ROOTLESS_BIN = j("bin/pasta"), j("bin/dockerd-rootless.sh")
        tune.FSTRIM_DROPIN = j("systemd/system/fstrim.timer.d/60-sharedbox-offpeak.conf")

    def tearDown(self):
        (
            tune.subprocess.run, tune.tune_setting, tune.systemd_enabled,
            tune.CACHE_ENV_D, tune.CACHE_PROFILE, tune.EPB_GLOB, tune.CPUIDLE_CUR, tune.CPUIDLE_AVAIL,
            tune.DOCKER_PASTA_DROPIN, tune.PASTA_BIN, tune.DOCKER_ROOTLESS_BIN,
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

    def test_docker_pasta_dropin(self):
        os.makedirs(os.path.join(self.tmp, "bin"))
        open(tune.PASTA_BIN, "w").close()
        open(tune.DOCKER_ROOTLESS_BIN, "w").close()
        self.assertIn("written", tune.apply_docker_pasta())
        self.assertIn("DOCKERD_ROOTLESS_ROOTLESSKIT_NET=pasta", open(tune.DOCKER_PASTA_DROPIN).read())
        self.assertTrue(tune.check_docker_pasta()[0]["ok"])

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
        """TUNE_SWAP=false left the swap file on: every step tests "0"/"no"/"off"."""
        import sbcommon
        for raw, want in (("false", "0"), ("False", "0"), ("true", "1"), ("auto", "auto"), ("off", "off")):
            with mock.patch.object(sbcommon, "load_config", lambda *a, **k: {"TUNE_SWAP": raw}):
                self.assertEqual(tune.tune_setting("TUNE_SWAP"), want, raw)
        with mock.patch.object(sbcommon, "load_config", lambda *a, **k: {"TUNE_CONSOLE_BLANK": "true"}):
            self.assertEqual(tune.console_blank_minutes(), tune.CONSOLE_BLANK_MIN)   # not 1 minute


if __name__ == "__main__":
    unittest.main()
