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
            self.assertIn("on (", tune.apply_mitigations())   # default: the kernel's protections stay on
            self.assertFalse(os.path.exists(tune.GRUB_DROPIN))
            self.setting["TUNE_CPU_MITIGATIONS"] = "off"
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


class AuditSettings(unittest.TestCase):
    """ssh login message, connection reuse, test workers, kvm rule (paths faked, no root)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = (tune.PAM_SSHD, tune.SSH_MUX, tune.SSHD_CONF, tune.AGENT_ENV_D, tune.AGENT_PROFILE,
                      tune.ssh_mux_body, tune.tune_setting, tune.KVM_RULE, tune.KVM_DEV, tune.subprocess.run)
        j = lambda n: os.path.join(self.tmp, n)  # noqa: E731
        tune.PAM_SSHD, tune.SSH_MUX, tune.SSHD_CONF = j("pam-sshd"), j("cfg.d/mux.conf"), j("sshd.d/s.conf")
        tune.AGENT_ENV_D, tune.AGENT_PROFILE, tune.KVM_RULE = j("env.d/a.conf"), j("profile.d/a.sh"), j("k.rules")
        tune.KVM_DEV = j("nokvm")
        tune.tune_setting = lambda key, default="auto": default
        tune.subprocess.run = lambda cmd, **k: tune.subprocess.CompletedProcess(cmd, 0, "", "")

    def tearDown(self):
        (tune.PAM_SSHD, tune.SSH_MUX, tune.SSHD_CONF, tune.AGENT_ENV_D, tune.AGENT_PROFILE,
         tune.ssh_mux_body, tune.tune_setting, tune.KVM_RULE, tune.KVM_DEV, tune.subprocess.run) = self.saved

    def test_pam_motd_gets_noupdate_once_and_other_lines_kept(self):
        pam = ("@include common-auth\nsession    optional     pam_motd.so  motd=/run/motd.dynamic\n"
               "session    optional     pam_motd.so noupdate\n")
        with open(tune.PAM_SSHD, "w") as f:
            f.write(pam)
        tune.ssh_mux_body = lambda: ""
        self.assertIn("no login-message rebuild", tune.apply_ssh())
        text = open(tune.PAM_SSHD).read()
        self.assertIn("motd=/run/motd.dynamic noupdate\n", text)
        self.assertIn("@include common-auth", text)
        self.assertNotIn("login-message", tune.apply_ssh())  # second run: nothing left to change
        self.assertTrue(tune.check_ssh()[0]["ok"])

    def test_mux_written_for_fleet_and_removed_without_one(self):
        tune.ssh_mux_body = lambda: tune.MANAGED + "\nHost a 100.1.1.1\n    ControlMaster auto\n"
        self.assertIn("connection reuse", tune.apply_ssh())
        self.assertIn("ControlMaster auto", open(tune.SSH_MUX).read())
        tune.ssh_mux_body = lambda: ""
        tune.apply_ssh()
        self.assertFalse(os.path.exists(tune.SSH_MUX))

    def test_agent_env_half_the_cores_and_off_switch(self):
        tune.apply_agent_env()
        n = str(tune.test_workers())
        self.assertIn(f"VITEST_MAX_FORKS={n}", open(tune.AGENT_ENV_D).read())
        self.assertIn(f"export VITEST_MAX_FORKS=${{VITEST_MAX_FORKS:-{n}}}", open(tune.AGENT_PROFILE).read())
        tune.tune_setting = lambda key, default="auto": "0" if key == "TUNE_TEST_WORKERS" else default
        tune.apply_agent_env()
        self.assertFalse(os.path.exists(tune.AGENT_ENV_D))

    def test_kvm_rule(self):
        self.assertIn("rule written", tune.apply_kvm_rule())
        self.assertIn('MODE="0666"', open(tune.KVM_RULE).read())


class FleetOptimizations(unittest.TestCase):
    """kdump crashkernel strip, SATA LPM, journald cap, wired NIC tuning (paths and commands faked)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cmds = []
        self.saved = (
            tune.subprocess.run, tune.tune_setting, tune.virt, tune.read,
            tune.KDUMP_DEFAULT, tune.KDUMP_GRUB_SRC, tune.KDUMP_GRUB_DROPIN, tune.CRASH_SIZE_SYS,
            tune.SATA_LPM_RULE, tune.SATA_LPM_GLOB, tune.JOURNALD_DROPIN, tune.NIC_RULE,
            tune.wired_ports, tune.ethtool_bin, tune.os.path.isdir,
        )
        j = lambda n: os.path.join(self.tmp, n)  # noqa: E731
        self.setting = {}
        tune.tune_setting = lambda key, default="auto": self.setting.get(key, default)
        tune.virt = lambda: ""
        tune.KDUMP_DEFAULT = j("kdump-tools")
        tune.KDUMP_GRUB_SRC = j("grub.d/kdump-tools.cfg")
        tune.KDUMP_GRUB_DROPIN = j("grub.d/zz-treehouse-no-kdump.cfg")
        tune.CRASH_SIZE_SYS = j("kexec_crash_size")
        tune.SATA_LPM_RULE = j("udev/65-sharedbox-sata-lpm.rules")
        tune.SATA_LPM_GLOB = j("scsi/host*/link_power_management_policy")
        tune.JOURNALD_DROPIN = j("journald.conf.d/60-sharedbox.conf")
        tune.NIC_RULE = j("udev/90-sharedbox-nic.rules")
        os.makedirs(j("grub.d"))
        real_isdir = tune.os.path.isdir
        tune.os.path.isdir = lambda p: True if p == "/etc/default/grub.d" else real_isdir(p)
        tune.subprocess.run = lambda cmd, **k: (self.cmds.append(cmd), tune.subprocess.CompletedProcess(cmd, 0, "", ""))[1]

    def tearDown(self):
        (
            tune.subprocess.run, tune.tune_setting, tune.virt, tune.read,
            tune.KDUMP_DEFAULT, tune.KDUMP_GRUB_SRC, tune.KDUMP_GRUB_DROPIN, tune.CRASH_SIZE_SYS,
            tune.SATA_LPM_RULE, tune.SATA_LPM_GLOB, tune.JOURNALD_DROPIN, tune.NIC_RULE,
            tune.wired_ports, tune.ethtool_bin, tune.os.path.isdir,
        ) = self.saved

    def test_kdump_stripped_by_default_and_kept_when_opted_in(self):
        open(tune.KDUMP_GRUB_SRC, "w").write('GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT crashkernel=512M"\n')
        open(tune.CRASH_SIZE_SYS, "w").write(str(512 * 1024 * 1024))
        self.assertIn("stripped", tune.apply_kdump())
        self.assertTrue(os.path.exists(tune.KDUMP_GRUB_DROPIN))
        self.assertIn("crashkernel=*", open(tune.KDUMP_GRUB_DROPIN).read())
        self.assertTrue(tune.check_kdump()[0]["ok"])

        self.setting["TUNE_KDUMP"] = "keep"
        self.assertIn("restored", tune.apply_kdump())
        self.assertFalse(os.path.exists(tune.KDUMP_GRUB_DROPIN))

    def test_sata_lpm_sets_all_hosts_and_rule(self):
        for h in ("host0", "host1"):
            d = os.path.join(self.tmp, "scsi", h)
            os.makedirs(d)
            open(os.path.join(d, "link_power_management_policy"), "w").write("keep_firmware_settings\n")
        self.assertIn("updated 2", tune.apply_sata_lpm())
        self.assertTrue(os.path.exists(tune.SATA_LPM_RULE))
        self.assertTrue(tune.check_sata_lpm()[0]["ok"])

    def test_journald_cap_written_once(self):
        self.assertIn("updated", tune.apply_journald())
        self.assertIn("SystemMaxUse=200M", open(tune.JOURNALD_DROPIN).read())
        self.assertNotIn("updated", tune.apply_journald())
        self.assertTrue(tune.check_journald()[0]["ok"])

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
            msg = tune.apply_nic()
            self.assertIn("udp-gro-forwarding", msg)
            self.assertTrue(os.path.exists(tune.NIC_RULE))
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
            self.assertIn("queue=fq", tune.apply_nic())
            self.assertIn(["/usr/sbin/tc", "qdisc", "replace", "dev", "eno1", "root", "fq"], self.cmds)
            self.assertTrue(next(r for r in tune.check_nic() if "queue" in r["name"])["ok"])
            # a queue someone chose on purpose is left alone
            qdisc["eno1"] = "qdisc cake 8001: root refcnt 2\n"
            self.cmds.clear()
            tune.apply_nic()
            self.assertFalse(any(c[1:3] == ["qdisc", "replace"] for c in self.cmds))
        finally:
            tune.os.path.exists, tune.read, tune.tc_bin = real_exists, real_read, real_tc


class AgentLayerOptimizations(unittest.TestCase):
    """Per-user Node compile cache, Intel EPB + cpuidle teo, system git perf, rootless Docker pasta,
    off-peak fstrim, extended earlyoom and vhost udev rules (paths and commands faked)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = (
            tune.subprocess.run, tune.tune_setting, tune.systemd_enabled,
            tune.CACHE_ENV_D, tune.CACHE_PROFILE, tune.EPB_GLOB, tune.CPUIDLE_CUR, tune.CPUIDLE_AVAIL,
            tune.GIT_SYSTEM_CONFIG, tune.DOCKER_PASTA_DROPIN, tune.PASTA_BIN, tune.DOCKER_ROOTLESS_BIN,
            tune.FSTRIM_DROPIN, tune.KVM_RULE, tune.KVM_DEV, tune.VHOST_DEVS,
        )
        j = lambda n: os.path.join(self.tmp, n)  # noqa: E731
        self.setting = {}
        tune.tune_setting = lambda key, default="auto": self.setting.get(key, default)
        tune.CACHE_ENV_D, tune.CACHE_PROFILE = j("env.d/caches.conf"), j("profile.d/caches.sh")
        tune.EPB_GLOB = j("cpu/cpu*/power/energy_perf_bias")
        tune.CPUIDLE_CUR, tune.CPUIDLE_AVAIL = j("cpuidle/current_governor"), j("cpuidle/available_governors")
        tune.GIT_SYSTEM_CONFIG = j("gitconfig")
        tune.DOCKER_PASTA_DROPIN = j("systemd/user/docker.service.d/60-sharedbox-pasta.conf")
        tune.PASTA_BIN, tune.DOCKER_ROOTLESS_BIN = j("bin/pasta"), j("bin/dockerd-rootless.sh")
        tune.FSTRIM_DROPIN = j("systemd/system/fstrim.timer.d/60-sharedbox-offpeak.conf")
        tune.KVM_RULE, tune.KVM_DEV, tune.VHOST_DEVS = j("udev/kvm.rules"), j("dev/kvm"), (j("dev/vhost-net"),)

    def tearDown(self):
        (
            tune.subprocess.run, tune.tune_setting, tune.systemd_enabled,
            tune.CACHE_ENV_D, tune.CACHE_PROFILE, tune.EPB_GLOB, tune.CPUIDLE_CUR, tune.CPUIDLE_AVAIL,
            tune.GIT_SYSTEM_CONFIG, tune.DOCKER_PASTA_DROPIN, tune.PASTA_BIN, tune.DOCKER_ROOTLESS_BIN,
            tune.FSTRIM_DROPIN, tune.KVM_RULE, tune.KVM_DEV, tune.VHOST_DEVS,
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

    def test_git_system_perf_defaults(self):
        self.assertIn("updated", tune.apply_git())
        self.assertTrue(tune.check_git()[0]["ok"])
        self.assertNotIn("updated", tune.apply_git())

    def test_docker_pasta_dropin(self):
        os.makedirs(os.path.join(self.tmp, "bin"))
        open(tune.PASTA_BIN, "w").close()
        open(tune.DOCKER_ROOTLESS_BIN, "w").close()
        self.assertIn("written", tune.apply_docker_pasta())
        self.assertIn("DOCKERD_ROOTLESS_ROOTLESSKIT_NET=pasta", open(tune.DOCKER_PASTA_DROPIN).read())
        self.assertTrue(tune.check_docker_pasta()[0]["ok"])

    def test_earlyoom_protects_live_agent_comms_and_kvm_vhost(self):
        avoid = tune.EARLYOOM_ARGS.split("--avoid ", 1)[1]
        for comm in ("node", "node-MainThread", "MainThread"):  # every Node program; must stay killable
            self.assertNotIn(f"|{comm}|", avoid)
        for comm in ("antigravity", "t3|", "claude|", "sharedbox-gate", "sharedbox-netgu", "t3-resource-mon",
                     "cloudflared", "rootlesskit", "pasta.*", "clang[+][+]", "g[+][+]"):
            self.assertIn(comm, tune.EARLYOOM_ARGS)
        self.assertNotIn("\\+", tune.EARLYOOM_ARGS)
        tune.subprocess.run = lambda cmd, **k: tune.subprocess.CompletedProcess(cmd, 0, "", "")
        tune.apply_kvm_rule()
        body = open(tune.KVM_RULE).read()
        self.assertIn('KERNEL=="vhost-net"', body)
        self.assertIn('KERNEL=="vhost-vsock"', body)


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


class Snap(unittest.TestCase):
    """snapd removal: only seeded snaps -> removed and pinned; other snaps -> kept unless TUNE_SNAP=remove; never
    when apt would take real packages with it (apt faked)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = (tune.subprocess.run, tune.tune_setting, tune.SNAP_DIR, tune.SNAP_PIN, tune.DPKG_QUERY)
        tune.DPKG_QUERY = sys.executable   # snap checks only run where dpkg is
        self.setting, self.cmds, self.installed = {}, [], True
        self.plan = "Purg ubuntu-server-minimal [1.5]\nPurg snapd [2.78]\n"
        tune.tune_setting = lambda key, default="auto": self.setting.get(key, default)
        tune.SNAP_DIR = os.path.join(self.tmp, "snaps")
        tune.SNAP_PIN = os.path.join(self.tmp, "prefs", "60-sharedbox-no-snapd")
        os.makedirs(tune.SNAP_DIR)
        for f in ("core24_2307.snap", "snapd_28332.snap", "hwctl_146.snap", "hwctl_131.snap"):
            open(os.path.join(tune.SNAP_DIR, f), "w").close()
        os.mkdir(os.path.join(tune.SNAP_DIR, "partial"))

        def fake_run(cmd, **k):
            self.cmds.append(cmd)
            ok = lambda out="": tune.subprocess.CompletedProcess(cmd, 0, out, "")  # noqa: E731
            if cmd[0] == "dpkg-query":
                return ok("install ok installed" if self.installed else "deinstall ok config-files")
            if cmd[:2] == ["apt-get", "-s"]:
                return ok(self.plan)
            if cmd[0] == "apt-cache":
                return ok("ubuntu-server-minimal\n  Depends: openssh-server\n  Depends: <virtual-x>\n"
                          "  Recommends: snapd\n  Suggests: foo\n")
            if cmd[0] == "apt-get" and "purge" in cmd:
                self.installed = False
            return ok()
        tune.subprocess.run = fake_run

    def tearDown(self):
        tune.subprocess.run, tune.tune_setting, tune.SNAP_DIR, tune.SNAP_PIN, tune.DPKG_QUERY = self.saved

    def test_seeded_snaps_only_removed_and_pinned(self):
        self.assertEqual(tune.installed_snaps(), ["core24", "hwctl", "snapd"])
        self.assertFalse(tune.check_snap()[0]["ok"])
        self.assertIn("removed snapd", tune.apply_snap())
        self.assertIn(["apt-mark", "manual", "openssh-server"], self.cmds)  # the server stays installed
        self.assertIn("Pin-Priority: -10", open(tune.SNAP_PIN).read())
        self.assertEqual(tune.check_snap(), [])
        self.assertEqual(tune.apply_snap(), "snap: not installed")

    def test_other_snaps_kept_unless_remove(self):
        open(os.path.join(tune.SNAP_DIR, "canonical-livepatch_428.snap"), "w").close()
        self.assertIn("kept", tune.apply_snap())
        self.assertEqual(tune.check_snap()[0]["kind"], "owner")
        self.assertFalse(any("purge" in c and "-s" not in c for c in self.cmds))
        self.setting["TUNE_SNAP"] = "remove"
        self.assertIn("canonical-livepatch", tune.apply_snap())
        self.assertFalse(self.installed)

    def test_never_when_apt_would_remove_real_packages(self):
        self.plan += "Remv apparmor [4.1]\n"
        self.assertIn("would also remove apparmor", tune.apply_snap())
        self.assertTrue(self.installed)

    def test_keep_removes_our_pin(self):
        os.makedirs(os.path.dirname(tune.SNAP_PIN))
        open(tune.SNAP_PIN, "w").write(tune.SNAP_PIN_BODY)
        self.setting["TUNE_SNAP"] = "keep"
        self.assertIn("kept", tune.apply_snap())
        self.assertFalse(os.path.exists(tune.SNAP_PIN))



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
        ours = [put("ssh/sshd_config.d/60-sharedbox-sessions.conf", tune.SSHD_BODY),
                put("security/limits.d/60-sharedbox-nofile.conf", tune.MANAGED + ": x\n"),
                put("apt/preferences.d/60-sharedbox-no-snapd", tune.SNAP_PIN_BODY)]
        theirs = [put("ssh/sshd_config.d/50-own.conf", "MaxSessions 5\n"),
                  put("sharedbox/sharedbox.conf", tune.MANAGED + "\n"),      # the owner's settings stay
                  put("systemd/network/80-sharedbox-wifi.network", "# managed by treehouse (installed as ...)\n")]
        pam = put("pam.d/sshd", "session optional pam_motd.so motd=/run/motd.dynamic noupdate\n"
                                "session optional pam_motd.so noupdate\n")
        conffile = put("default/earlyoom", tune.EARLYOOM_BODY)   # the package's own file: its default comes back
        gone = tune.revert(root, pam, installed=lambda n: n == "earlyoom")
        self.assertEqual(sorted(p for p in gone if not p.endswith(")")), sorted(ours))
        with open(conffile) as f:
            self.assertEqual(tune.earlyoom_args(f.read()), "-r 3600")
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
        from unittest import mock
        import sbcommon
        for raw, want in (("false", "0"), ("False", "0"), ("true", "1"), ("auto", "auto"), ("off", "off")):
            with mock.patch.object(sbcommon, "load_config", lambda *a, **k: {"TUNE_SWAP": raw}):
                self.assertEqual(tune.tune_setting("TUNE_SWAP"), want, raw)
        with mock.patch.object(sbcommon, "load_config", lambda *a, **k: {"TUNE_CONSOLE_BLANK": "true"}):
            self.assertEqual(tune.console_blank_minutes(), tune.CONSOLE_BLANK_MIN)   # not 1 minute


if __name__ == "__main__":
    unittest.main()
