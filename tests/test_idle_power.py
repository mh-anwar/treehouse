"""sharedbox-tune idle power: SATA link power per port, console blanking, PCI runtime power for USB controllers and the
management engine, the CPU power mode ("boost when busy" on HWP CPUs), and the read-only power report. Every
decision runs against a fake /sys, /proc and /dev tree. Stdlib only, no root:
    python3 -m unittest tests.test_idle_power -v"""

import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
loader = importlib.machinery.SourceFileLoader("sbtune_idle", os.path.join(ROOT, "lib", "sharedbox-tune"))
tune = importlib.util.module_from_spec(importlib.util.spec_from_loader("sbtune_idle", loader))
loader.exec_module(tune)


class FakeTree(unittest.TestCase):
    """A temp dir standing in for /sys, /proc and /dev, plus settings and commands faked."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.sys, self.proc, self.dev = (os.path.join(self.root, d) for d in ("sys", "proc", "devroot"))
        self.setting = {}
        self.cmds = []
        for name, val in (("SYS", self.sys), ("PROC", self.proc), ("DEV_ROOT", self.dev),
                          ("CPU_SYS", os.path.join(self.sys, "devices/system/cpu")),
                          ("EPB_GLOB", os.path.join(self.sys, "devices/system/cpu/cpu[0-9]*/power/energy_perf_bias")),
                          ("CPUIDLE_CUR", os.path.join(self.sys, "devices/system/cpu/cpuidle/current_governor")),
                          ("CPUIDLE_AVAIL", os.path.join(self.sys, "devices/system/cpu/cpuidle/available_governors")),
                          ("SATA_LPM_RULE", os.path.join(self.root, "udev/65-sharedbox-sata-lpm.rules")),
                          ("SATA_LPM_REFUSED", os.path.join(self.root, "run/sata-lpm-refused.json")),
                          ("SESSIONS_DIR", os.path.join(self.root, "run/sessions")),
                          ("CONSOLE_TTY", os.path.join(self.root, "tty1")),
                          ("POWER_CACHE", os.path.join(self.root, "power.json")),
                          ("WIFI_CONFIGS", (os.path.join(self.root, "etc/wifi/wpa_supplicant.conf"),
                                            os.path.join(self.root, "run/netplan/wpa-*.conf")))):
            p = mock.patch.object(tune, name, val)
            p.start()
            self.addCleanup(p.stop)
        for name, fn in (("tune_setting", lambda key, default="auto": self.setting.get(key, default)),
                         ("systemd_active", lambda unit: False),
                         ("subprocess", mock.Mock(run=self.fake_run, CompletedProcess=tune.subprocess.CompletedProcess,
                                                  SubprocessError=tune.subprocess.SubprocessError))):
            p = mock.patch.object(tune, name, fn)
            p.start()
            self.addCleanup(p.stop)
        self.put("proc/self/mountinfo", "")
        self.put("proc/swaps", "Filename Type Size Used Priority\n")
        self.put("proc/cmdline", "BOOT_IMAGE=/vmlinuz root=UUID=x ro\n")

    unit_rc = {"is-enabled": 1, "is-active": 1}   # the watcher isn't set up yet

    def fake_run(self, cmd, **kw):
        self.cmds.append(cmd)
        rc = self.unit_rc.get(cmd[1], 0) if cmd[:1] == ["systemctl"] and len(cmd) > 1 else 0
        out = "Linux version 7.0.0\n" if cmd[:2] == ["journalctl", "-k"] else ""   # a readable kernel log is never empty
        return tune.subprocess.CompletedProcess(cmd, rc, out, "")

    def put(self, rel, text=""):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        return p

    def get(self, rel):
        with open(os.path.join(self.root, rel)) as f:
            return f.read().strip()

    def link(self, rel, target_rel):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        os.makedirs(os.path.join(self.root, target_rel), exist_ok=True)
        os.symlink(os.path.join(self.root, target_rel), p)


class SataPorts(FakeTree):
    """Which SATA ports may save link power: only ports with nothing in use behind them."""

    def host(self, n, disk=None, parts=(), majmin=8, policy="max_performance", optical=False):
        h = f"sys/class/scsi_host/host{n}"
        self.put(f"{h}/link_power_management_policy", policy + "\n")
        if disk is None:
            os.makedirs(os.path.join(self.root, h, "device"), exist_ok=True)   # an empty port: no target
            return
        d = f"{h}/device/target{n}:0:0/{n}:0:0:0/block/{disk}"
        self.put(f"{d}/dev", f"{11 if optical else majmin}:{0 if optical else n * 16}\n")
        os.makedirs(os.path.join(self.root, d, "holders"), exist_ok=True)
        self.put(f"devroot/dev/{disk}")
        for i in parts:
            self.put(f"{d}/{disk}{i}/partition", f"{i}\n")
            self.put(f"{d}/{disk}{i}/dev", f"{majmin}:{n * 16 + i}\n")
            os.makedirs(os.path.join(self.root, d, f"{disk}{i}", "holders"), exist_ok=True)
            self.put(f"devroot/dev/{disk}{i}")
        return d

    def mounts(self, *lines):
        self.put("proc/self/mountinfo", "".join(
            f"{i + 20} 1 {mm} / {target} rw,noatime - {fs} {src} rw\n" for i, (mm, target, fs, src) in enumerate(lines)))

    def plan(self):
        return {os.path.basename(os.path.dirname(p)): (want, why) for p, _cur, want, why in tune.sata_lpm_plan()}

    def policy(self, n):
        return self.get(f"sys/class/scsi_host/host{n}/link_power_management_policy")

    def nvme_root(self):
        self.put("devroot/dev/nvme0n1p2")
        self.mounts(("259:2", "/", "ext4", "/dev/nvme0n1p2"))

    def test_nvme_root_unmounted_ssd_and_dvd_save_power(self):
        self.nvme_root()
        self.host(0, "sda", parts=(1, 2, 3), policy="max_performance")
        self.host(1, "sr0", optical=True)
        self.host(2)   # empty port: not touched (the kernel refuses writes there)
        plan = self.plan()
        self.assertEqual(set(plan), {"host0", "host1"})
        self.assertEqual(plan["host0"][0], "med_power_with_dipm")
        self.assertEqual(plan["host1"][0], "med_power_with_dipm")
        self.assertIn("2 idle", tune.apply_sata_lpm())
        self.assertEqual((self.policy(0), self.policy(1)), ("med_power_with_dipm", "med_power_with_dipm"))
        self.assertEqual(self.policy(2), "max_performance")
        self.assertTrue(tune.read(tune.SATA_LPM_RULE).startswith(tune.MANAGED))
        self.assertIn(["systemctl", "enable", "--now", tune.SATA_WATCH_UNIT], self.cmds)
        self.assertTrue(tune.check_sata_lpm()[0]["ok"])

    def test_on_nixos_the_watcher_is_enabled_by_a_file(self):
        attached = sbtestenv.on_nixos(self)
        self.nvme_root()
        self.host(0, "sda", parts=(1,), policy="max_performance")
        self.assertIn("1 idle", tune.apply_sata_lpm())
        self.assertTrue(os.path.exists(os.path.join(attached, "multi-user.target.d",
                                                    f"50-sharedbox-enable-{tune.SATA_WATCH_UNIT}.conf")))
        self.assertIn(["systemctl", "start", tune.SATA_WATCH_UNIT], self.cmds)
        self.assertFalse([c for c in self.cmds if c[:2] == ["systemctl", "enable"]])

    def test_a_port_that_refuses_link_power_management_is_not_reported_as_treehouses_failure(self):
        """A VM's emulated AHCI (an empty CD drive) answers "not supported": noted for this boot, left as it is, and
        `box tune` doesn't send an agent to fix it."""
        import builtins
        import errno
        self.nvme_root()
        self.host(1, "sr0", optical=True)
        real_open = builtins.open

        def refusing(path, mode="r", *a, **kw):
            if "w" in mode and str(path).endswith("host1/link_power_management_policy"):
                raise OSError(errno.EOPNOTSUPP, "Operation not supported")
            return real_open(path, mode, *a, **kw)
        os.makedirs(os.path.join(self.root, "run"), exist_ok=True)
        with mock.patch("builtins.open", refusing):
            self.assertIn("0 idle", tune.apply_sata_lpm())
        self.assertEqual(self.policy(1), "max_performance")
        self.assertEqual(tune.sata_lpm_refused(), {"host1": "med_power_with_dipm"})
        self.assertIn("no link power management", self.plan()["host1"][1])
        self.assertTrue(tune.check_sata_lpm()[0]["ok"])

    def test_disk_mounted_later_goes_back_to_full_speed(self):
        self.nvme_root()
        self.host(0, "sda", parts=(1, 2))
        tune.sata_lpm_sync()
        self.assertEqual(self.policy(0), "med_power_with_dipm")
        self.mounts(("259:2", "/", "ext4", "/dev/nvme0n1p2"), ("8:2", "/mnt/old", "ext4", "/dev/sda2"))
        self.assertFalse(tune.check_sata_lpm()[0]["ok"])   # the check notices before the watcher acts
        self.assertEqual(tune.sata_lpm_sync(), 1)
        self.assertEqual(self.policy(0), "max_performance")
        self.assertIn("sda2", self.plan()["host0"][1])
        self.mounts(("259:2", "/", "ext4", "/dev/nvme0n1p2"))   # unmounted again: back to saving
        tune.sata_lpm_sync()
        self.assertEqual(self.policy(0), "med_power_with_dipm")

    def test_hub_root_on_lvm_and_mounted_backup_disk_stay_at_full_speed(self):
        self.host(0, "sda", parts=(1, 2, 3))   # backup disk, sda3 mounted
        d = self.host(3, "sdb", parts=(1, 2, 3))   # system disk: /boot on sdb2, root LVM on sdb3
        os.makedirs(os.path.join(self.root, d, "sdb3", "holders", "dm-0"))
        self.put("devroot/dev/dm-0")
        os.symlink(os.path.join(self.dev, "dev/dm-0"), os.path.join(self.dev, "dev/mapper-root"))
        self.mounts(("252:0", "/", "ext4", "/dev/mapper-root"), ("8:50", "/boot", "ext4", "/dev/sdb2"),
                    ("8:3", "/srv/backup", "ext4", "/dev/sda3"))
        plan = self.plan()
        self.assertEqual(plan["host0"][0], "max_performance")
        self.assertEqual(plan["host3"][0], "max_performance")
        tune.apply_sata_lpm()
        self.assertEqual((self.policy(0), self.policy(3)), ("max_performance", "max_performance"))
        self.assertTrue(tune.check_sata_lpm()[0]["ok"])

    def test_lvm_raid_or_encryption_without_a_mount_counts_as_in_use(self):
        self.nvme_root()
        d = self.host(0, "sda", parts=(1,))
        os.makedirs(os.path.join(self.root, d, "sda1", "holders", "md0"))
        self.assertEqual(self.plan()["host0"], ("max_performance", "sda1 in LVM, RAID or encryption"))

    def test_swap_partition_counts_as_in_use(self):
        self.nvme_root()
        self.host(0, "sda", parts=(1, 2))
        self.put("proc/swaps", "Filename Type Size Used Priority\n/dev/sda2 partition 8388604 0 -2\n")
        self.assertEqual(self.plan()["host0"][0], "max_performance")

    def test_mount_by_device_number_alone(self):
        self.host(0, "sda", parts=(1,))
        self.mounts(("8:1", "/", "ext4", "/dev/root"))   # /dev/root doesn't exist; the device number says it all
        self.assertEqual(self.plan()["host0"][0], "max_performance")

    def test_btrfs_member_counts_as_in_use(self):
        self.nvme_root()
        self.host(0, "sda", parts=(1,))
        os.makedirs(os.path.join(self.sys, "fs/btrfs/1234-abcd/devices/sda1"))
        self.assertEqual(self.plan()["host0"][0], "max_performance")

    def test_unsure_means_full_speed_everywhere(self):
        self.host(0, "sda", parts=(1,))
        self.mounts(("0:44", "/tank", "zfs", "tank"))
        self.assertEqual(self.plan()["host0"][0], "max_performance")
        self.mounts(("0:45", "/data", "btrfs", "/dev/disk/by-uuid/gone"))   # can't be named, no device number
        self.assertEqual(self.plan()["host0"][0], "max_performance")

    def test_performance_and_off_settings(self):
        self.nvme_root()
        self.host(0, "sda", parts=(1,), policy="med_power_with_dipm")
        self.setting["TUNE_SATA_LPM"] = "performance"
        tune.apply_sata_lpm()
        self.assertEqual(self.policy(0), "max_performance")
        self.assertNotIn(["systemctl", "enable", "--now", tune.SATA_WATCH_UNIT], self.cmds)
        self.setting["TUNE_SATA_LPM"] = "0"
        self.assertEqual(tune.sata_lpm_plan(), [])
        self.assertIn("off", tune.apply_sata_lpm())
        self.assertEqual(tune.check_sata_lpm(), [])

    def test_save_mode_lowers_every_port_and_replaces_a_hand_written_rule(self):
        self.host(0, "sda", parts=(1, 2))
        self.host(1, "sr0", optical=True)
        self.mounts(("8:2", "/", "ext4", "/dev/sda2"))   # the system disk: in use, saves power anyway
        self.put("udev/65-sharedbox-sata-lpm.rules", 'SUBSYSTEM=="scsi_host", RUN+="echo med_power_with_dipm"\n')
        self.setting["TUNE_SATA_LPM"] = "save"
        msg = tune.apply_sata_lpm()
        self.assertIn("2 port(s) at med_power_with_dipm", msg)
        self.assertIn("rule written", msg)
        self.assertEqual((self.policy(0), self.policy(1)), ("med_power_with_dipm", "med_power_with_dipm"))
        rule = self.get("udev/65-sharedbox-sata-lpm.rules")
        self.assertTrue(rule.startswith(tune.MANAGED))
        self.assertIn("echo med_power_with_dipm > /sys%p/link_power_management_policy", rule)
        self.assertNotIn(["systemctl", "enable", "--now", tune.SATA_WATCH_UNIT], self.cmds)
        res = tune.check_sata_lpm()
        self.assertTrue(res[0]["ok"])
        self.assertEqual((res[1]["ok"], res[1]["now"]), (True, "none"))
        self.assertNotIn("rule written", tune.apply_sata_lpm())   # idempotent
        # back to auto: the rule goes back to full speed at start, and the system disk's port is raised
        self.setting["TUNE_SATA_LPM"] = "auto"
        self.assertFalse(tune.check_sata_lpm()[0]["ok"])
        tune.apply_sata_lpm()
        self.assertNotIn("med_power_with_dipm", self.get("udev/65-sharedbox-sata-lpm.rules"))
        self.assertEqual((self.policy(0), self.policy(1)), ("max_performance", "med_power_with_dipm"))

    def test_save_mode_reports_link_errors(self):
        self.host(0, "sda", parts=(1,))
        self.setting["TUNE_SATA_LPM"] = "save"
        log = ("ata1: SATA link up 6.0 Gbps (SStatus 133 SControl 300)\n"
               "ata1.00: exception Emask 0x10 SAct 0x0 SErr 0x40000 action 0x6 frozen\n"
               "ata1: SError: { CommWake }\n"
               "ata1: hard resetting link\n")
        self.fake_run = lambda cmd, **kw: tune.subprocess.CompletedProcess(cmd, 0, log, "")
        tune.subprocess.run = self.fake_run
        res = [r for r in tune.check_sata_lpm() if "link errors" in r["name"]][0]
        self.assertFalse(res["ok"])
        self.assertEqual(res["kind"], "owner")
        self.assertTrue(res["now"].startswith("3, first: ata1.00: exception"), res["now"])
        tune.subprocess.run = lambda cmd, **kw: tune.subprocess.CompletedProcess(
            cmd, 1, "", "No journal files were opened due to insufficient permissions.")
        self.assertEqual([r for r in tune.check_sata_lpm() if "link errors" in r["name"]], [])
        # an account with a journal of its own: rc 0 and nothing at all (-q hides the note): unreadable, not "none"
        tune.subprocess.run = lambda cmd, **kw: tune.subprocess.CompletedProcess(cmd, 0, "", "")
        self.assertEqual([r for r in tune.check_sata_lpm() if "link errors" in r["name"]], [])

    def test_watcher_enabled_only_when_needed(self):
        self.nvme_root()
        self.host(0, "sda", parts=(1,))
        self.unit_rc = {"is-enabled": 0, "is-active": 0}
        tune.apply_sata_lpm()
        self.assertFalse([c for c in self.cmds if c[1] in ("enable", "start")], self.cmds)
        self.unit_rc = {"is-enabled": 0, "is-active": 3}
        tune.apply_sata_lpm()
        self.assertIn(["systemctl", "start", tune.SATA_WATCH_UNIT], self.cmds)
        self.assertNotIn(["systemctl", "enable", "--now", tune.SATA_WATCH_UNIT], self.cmds)

    def test_watch_loop_resyncs_on_a_mount_change(self):
        self.nvme_root()
        self.host(0, "sda", parts=(1, 2))
        r, w = os.pipe()
        src = os.fdopen(r, "rb", buffering=0)
        self.addCleanup(src.close)
        drained = []
        import select
        sources = [(src, select.POLLIN, lambda: drained.append(os.read(r, 100)))]
        real_sync = tune.sata_lpm_sync
        calls = []

        def sync():
            calls.append(real_sync())
            if len(calls) == 1:   # after the start-up sync the port saves power; then sda2 gets mounted
                self.assertEqual(self.policy(0), "med_power_with_dipm")
                self.mounts(("259:2", "/", "ext4", "/dev/nvme0n1p2"), ("8:2", "/mnt/old", "ext4", "/dev/sda2"))
                os.write(w, b"x")   # the pipe stands in for mountinfo's POLLPRI
            return calls[-1]
        with mock.patch.object(tune, "sata_lpm_sync", sync):
            t = time.monotonic()
            tune.sata_watch_loop(sources, rounds=1, timeout_ms=5000, debounce=0.05)
            self.assertLess(time.monotonic() - t, 2)   # woken by the event, not the 5 s fallback
        self.assertEqual(drained, [b"x"])
        self.assertEqual(len(calls), 2)                 # start-up, then after the change
        self.assertEqual(self.policy(0), "max_performance")
        os.close(w)

    def test_raise_happens_before_lowering(self):
        self.nvme_root()
        self.host(0, "sda", parts=(1,), policy="max_performance")
        self.host(1, "sdb", parts=(1,), policy="med_power_with_dipm")
        self.put("devroot/dev/sdb1")
        self.mounts(("259:2", "/", "ext4", "/dev/nvme0n1p2"), ("8:17", "/data", "ext4", "/dev/sdb1"))
        order = []
        real_open = open

        def spy(path, mode="r", *a, **k):
            if "w" in mode and "link_power" in str(path):
                order.append(os.path.basename(os.path.dirname(path)))
            return real_open(path, mode, *a, **k)
        with mock.patch("builtins.open", spy):
            tune.sata_lpm_sync()
        self.assertEqual(order, ["host1", "host0"])


class ConsoleBlank(FakeTree):
    def setUp(self):
        super().setUp()
        self.put("sys/module/kernel/parameters/consoleblank", "0\n")
        self.put("tty1")

    def test_blanks_after_five_minutes(self):
        self.assertIn("after 5 min (set)", tune.apply_console_blank())
        self.assertEqual(self.get("tty1"), "\033[9;5]\033[14;5]")   # setterm --blank 5 --powerdown 5
        res = tune.check_console_blank()
        self.assertFalse(res[0]["ok"])   # the fake kernel parameter doesn't follow the console
        self.put("sys/module/kernel/parameters/consoleblank", "300\n")
        self.assertTrue(tune.check_console_blank()[0]["ok"])
        self.assertEqual(tune.apply_console_blank(), "console blanking: after 5 min")

    def test_minutes_setting(self):
        self.setting["TUNE_CONSOLE_BLANK"] = "10"
        tune.apply_console_blank()
        self.assertEqual(self.get("tty1"), "\033[9;10]\033[14;10]")

    def test_minutes_clamped_to_an_hour(self):
        self.setting["TUNE_CONSOLE_BLANK"] = "600"
        tune.apply_console_blank()
        self.assertEqual(self.get("tty1"), "\033[9;60]\033[14;60]")

    def test_left_alone(self):
        for case, setup in (("off", lambda: self.setting.update(TUNE_CONSOLE_BLANK="off")),
                            ("kernel line", lambda: self.put("proc/cmdline", "ro consoleblank=0\n")),
                            ("desktop", lambda: self.put("run/sessions/3", "UID=1000\nTYPE=wayland\n"))):
            with self.subTest(case):
                setup()
                self.assertIn("left alone", tune.apply_console_blank())
                self.assertEqual(self.get("tty1"), "")
                self.assertEqual(tune.check_console_blank(), [])

    def test_display_manager_counts_as_desktop(self):
        tune.systemd_active = lambda unit: unit == "display-manager.service"
        self.assertIn("a desktop runs here", tune.apply_console_blank())


class PciRuntimePower(FakeTree):
    def setUp(self):
        super().setUp()
        for dev, drv, ctl in (("0000:00:14.0", "xhci_hcd", "on"), ("0000:00:16.0", "mei_me", "on"),
                              ("0000:00:1a.0", "ehci-pci", "on"), ("0000:00:02.0", "i915", "on"),
                              ("0000:00:19.0", "e1000e", "on"), ("0000:00:1d.0", "ehci-pci", "auto")):
            self.put(f"sys/bus/pci/devices/{dev}/power/control", ctl + "\n")
            self.link(f"sys/bus/pci/devices/{dev}/driver", f"sys/bus/pci/drivers/{drv}")

    def ctl(self, dev):
        return self.get(f"sys/bus/pci/devices/{dev}/power/control")

    def test_usb_controllers_and_mei_only(self):
        self.assertFalse(tune.check_pci_pm()[0]["ok"])
        self.assertIn("(set 3)", tune.apply_pci_pm())
        for dev in ("0000:00:14.0", "0000:00:16.0", "0000:00:1a.0", "0000:00:1d.0"):
            self.assertEqual(self.ctl(dev), "auto", dev)
        self.assertEqual((self.ctl("0000:00:02.0"), self.ctl("0000:00:19.0")), ("on", "on"))   # GPU, network card
        self.assertTrue(tune.check_pci_pm()[0]["ok"])

    def test_network_over_usb_keeps_usb_controllers_on(self):
        self.link("sys/class/net/wlx0/device", "sys/devices/pci0000:00/0000:00:14.0/usb1/1-2/1-2:1.0")
        msg = tune.apply_pci_pm()
        self.assertIn("left on (the network may run over USB)", msg)
        self.assertEqual(self.ctl("0000:00:14.0"), "on")
        self.assertEqual(self.ctl("0000:00:16.0"), "auto")
        self.assertTrue(tune.check_pci_pm()[0]["ok"])

    def test_wifi_fallback_config_keeps_usb_controllers_on(self):
        for rel in ("etc/wifi/wpa_supplicant.conf", "run/netplan/wpa-wlan0.conf"):
            with self.subTest(rel):
                path = self.put(rel, "network={}\n")
                self.assertIn("left on", tune.apply_pci_pm())
                self.assertEqual(self.ctl("0000:00:14.0"), "on")
                self.assertEqual(self.ctl("0000:00:1a.0"), "on")
                self.assertEqual(self.ctl("0000:00:16.0"), "auto")   # the management engine still sleeps
                os.unlink(path)

    def test_off(self):
        self.setting["TUNE_PCI_PM"] = "off"
        self.assertIn("TUNE_PCI_PM=off", tune.apply_pci_pm())
        self.assertEqual(self.ctl("0000:00:14.0"), "on")
        self.assertEqual(tune.check_pci_pm(), [])


class CpuMode(FakeTree):
    def cpu(self, hwp=True, n=2):
        c = "sys/devices/system/cpu"
        if hwp:
            self.put(f"{c}/intel_pstate/status", "active\n")
            self.put(f"{c}/intel_pstate/hwp_dynamic_boost", "0\n")
        for i in range(n):
            self.put(f"{c}/cpu{i}/cpufreq/scaling_governor", "performance\n")
            self.put(f"{c}/cpu{i}/cpufreq/scaling_available_governors", "performance powersave\n")
            self.put(f"{c}/cpu{i}/power/energy_perf_bias", "6\n")
            if hwp:
                self.put(f"{c}/cpu{i}/cpufreq/energy_performance_preference", "performance\n")
        self.put(f"{c}/cpuidle/current_governor", "menu\n")
        self.put(f"{c}/cpuidle/available_governors", "menu teo\n")

    def g(self, rel):
        return self.get("sys/devices/system/cpu/" + rel)

    def test_auto_on_hwp_is_boost_when_busy(self):
        self.cpu(hwp=True)
        self.assertEqual(tune.cpu_mode(), "boost")
        self.assertFalse(tune.check_cpu()[0]["ok"])
        self.assertIn("boost when busy", tune.apply_governor())
        tune.apply_cpu_latency()
        for i in (0, 1):
            self.assertEqual(self.g(f"cpu{i}/cpufreq/scaling_governor"), "powersave")
            self.assertEqual(self.g(f"cpu{i}/cpufreq/energy_performance_preference"), tune.BOOST_EPP)
            self.assertEqual(self.g(f"cpu{i}/power/energy_perf_bias"), "4")
        self.assertEqual(self.g("intel_pstate/hwp_dynamic_boost"), "1")
        self.assertEqual(self.g("cpuidle/current_governor"), "teo")
        self.assertTrue(all(f["ok"] for f in tune.check_cpu() + tune.check_cpu_latency()))

    def test_governor_written_before_energy_preference(self):
        self.cpu(hwp=True)
        order = []
        real_open = open

        def kernel(path, mode="r", *a, **k):
            path = str(path)
            if "w" in mode and ("scaling_governor" in path or "energy_performance_preference" in path):
                cpu = re.search(r"/cpu(\d+)/", path).group(1)
                order.append((cpu, os.path.basename(path)))
                # like intel_pstate: no preference but performance while the governor is performance
                if path.endswith("energy_performance_preference") and \
                        self.g(f"cpu{cpu}/cpufreq/scaling_governor") == "performance":
                    raise OSError(16, "Device or resource busy")
            return real_open(path, mode, *a, **k)
        with mock.patch("builtins.open", kernel):
            tune.apply_governor()
        for cpu in ("0", "1"):
            self.assertLess(order.index((cpu, "scaling_governor")),
                            order.index((cpu, "energy_performance_preference")))
            self.assertEqual(self.g(f"cpu{cpu}/cpufreq/energy_performance_preference"), tune.BOOST_EPP)

    def test_auto_without_hwp_stays_performance(self):
        self.cpu(hwp=False)
        for setting in ("auto", "boost"):
            self.setting["TUNE_CPU_GOVERNOR"] = setting
            self.assertEqual(tune.cpu_mode(), "performance")
        tune.apply_governor()
        tune.apply_cpu_latency()
        self.assertEqual(self.g("cpu0/cpufreq/scaling_governor"), "performance")
        self.assertEqual(self.g("cpu0/power/energy_perf_bias"), "0")
        self.assertTrue(all(f["ok"] for f in tune.check_cpu() + tune.check_cpu_latency()))

    def test_passive_intel_pstate_is_not_hwp(self):
        self.cpu(hwp=True)
        self.put("sys/devices/system/cpu/intel_pstate/status", "passive\n")
        self.assertEqual(tune.cpu_mode(), "performance")

    def test_performance_setting_on_hwp_and_off(self):
        self.cpu(hwp=True)
        self.setting["TUNE_CPU_GOVERNOR"] = "performance"
        tune.apply_governor()
        self.assertEqual(self.g("cpu0/cpufreq/scaling_governor"), "performance")
        self.assertEqual(self.g("cpu0/cpufreq/energy_performance_preference"), "performance")
        self.setting["TUNE_CPU_GOVERNOR"] = "off"
        self.assertIn("left alone", tune.apply_governor())
        self.assertIn("left alone", tune.apply_cpu_latency())
        self.assertEqual(tune.check_cpu_latency(), [])


TURBOSTAT = ("Avg_MHz\tBusy%\tPkg%pc2\tPkg%pc3\tPkg%pc6\tPkg%pc8\tPk%pc10\tPkgWatt\tUncMHz\n"
             "3\t0.15\t22.84\t26.45\t0.00\t0.00\t0.00\t8.75\t4000\n")


class PowerReport(FakeTree):
    def test_parse_turbostat(self):
        s = tune.parse_turbostat(TURBOSTAT)
        self.assertEqual((s["watts"], s["pc3"], s["pc10"], s["uncore"]), (8.75, 26.45, 0.0, 4000.0))
        self.assertEqual(tune.deepest_pkg(s), ("PC3", 26.45))
        self.assertIsNone(tune.deepest_pkg({"pc2": 0.0, "watts": 3}))
        self.assertEqual(tune.parse_turbostat(""), {})

    def test_turbostat_columns_are_names_turbostat_knows(self):
        # turbostat refuses an unknown name outright (exit 234: no sample at all), e.g. "Pkg%pc10" for "Pk%pc10"
        known = {"PkgWatt", "UncMHz", "Pkg%pc2", "Pkg%pc3", "Pkg%pc6", "Pkg%pc7", "Pkg%pc8", "Pkg%pc9", "Pk%pc10"}
        self.assertTrue(set(tune.TURBOSTAT_COLUMNS) <= known, set(tune.TURBOSTAT_COLUMNS) - known)
        self.assertNotIn("Pkg%pc10", tune.TURBOSTAT_COLUMNS)
        tool = shutil.which("turbostat")
        if tool and os.geteuid() == 0:   # its --list shows what this CPU has, under the same spellings
            out = subprocess.run([tool, "--list"], capture_output=True, text=True, timeout=20).stdout
            listed = {c for c in out.replace("\n", ",").split(",") if "pc" in c or c in ("PkgWatt", "UncMHz")}
            self.assertTrue(listed <= set(tune.TURBOSTAT_COLUMNS) | {"Pkg%pc1", "CPU%pc"}, listed)
        self.assertEqual(tune.parse_turbostat("Pkg%pc9\tPk%pc10\n1.5\t2.5\n"), {"pc9": 1.5, "pc10": 2.5})

    def test_blockers_and_report(self):
        self.put("sys/module/kernel/parameters/consoleblank", "0\n")
        self.put("sys/class/drm/card1-HDMI-A-1/status", "connected\n")
        self.put("sys/class/drm/card1-HDMI-A-1/dpms", "On\n")
        self.put("sys/class/drm/card1-HDMI-A-1/enabled", "enabled\n")
        self.put("sys/class/drm/card1-DP-1/status", "disconnected\n")
        self.put("sys/bus/pci/devices/0000:03:00.0/link/l1_aspm", "0\n")
        self.link("sys/bus/pci/devices/0000:03:00.0/driver", "sys/bus/pci/drivers/r8169")
        self.put("sys/bus/pci/devices/0000:00:14.0/power/control", "on\n")
        self.link("sys/bus/pci/devices/0000:00:14.0/driver", "sys/bus/pci/drivers/xhci_hcd")
        d = "sys/devices/system/cpu/intel_uncore_frequency/package_00_die_00"
        for f, v in (("current_freq_khz", 4500000), ("initial_min_freq_khz", 800000),
                     ("initial_max_freq_khz", 4600000)):
            self.put(f"{d}/{f}", f"{v}\n")
        blk = tune.power_blockers()
        self.assertIn("a monitor is on (HDMI-A-1); the console never blanks", blk)
        self.assertTrue(any("ASPM" in b and "r8169" in b for b in blk), blk)
        self.assertTrue(any("always on: USB controller 0000:00:14.0" in b for b in blk), blk)
        with mock.patch.object(tune.os, "geteuid", lambda: 1000):
            lines = tune.power_lines(tune.take_power_sample())
        self.assertIn("only root", lines[0])
        self.assertIn("uncore clock: 4500 MHz (range 800-4600)", lines[1])
        self.put("power.json", json.dumps({**tune.parse_turbostat(TURBOSTAT), "ts": int(time.time()) - 600,
                                            "secs": 5}))
        lines = tune.power_lines()
        self.assertIn("8.8 W, deepest idle state PC3 (26% of the time) over 5 s (sampled 10 min ago)", lines[0])

    def test_direct_sample_from_energy_counter(self):
        self.put("sys/class/powercap/intel-rapl:0/energy_uj", "1000000\n")
        self.put("sys/class/powercap/intel-rapl:0/max_energy_range_uj", "262143328850\n")
        s = tune.power_sample_direct(0)
        self.assertEqual(s["watts"], 0.0)



class TailscaleAutoUpdate(FakeTree):
    """`tailscale debug prefs` faked: on when off, nothing when on, off switch, skipped without tailscale or sign-in."""

    def setUp(self):
        super().setUp()
        self.prefs = {"AutoUpdate": {"Check": True, "Apply": False}, "LoggedOut": False, "WantRunning": True}
        self.set_rc = 0
        p = mock.patch.object(tune, "shutil_which", lambda name: f"/usr/bin/{name}")
        p.start()
        self.addCleanup(p.stop)

    def fake_run(self, cmd, **kw):
        self.cmds.append(cmd)
        if cmd[1:3] == ["debug", "prefs"]:
            return tune.subprocess.CompletedProcess(cmd, 0, json.dumps(self.prefs), "")
        if cmd[1:3] == ["set", "--auto-update"]:
            if not self.set_rc:
                self.prefs["AutoUpdate"]["Apply"] = True
            return tune.subprocess.CompletedProcess(cmd, self.set_rc, "", "auto-updates are not supported here")
        return tune.subprocess.CompletedProcess(cmd, 0, "", "")

    def sets(self):
        return [c for c in self.cmds if c[1:2] == ["set"]]

    def test_turned_on_when_off(self):
        self.assertFalse(tune.check_tailscale_autoupdate()[0]["ok"])
        self.assertEqual(tune.apply_tailscale_autoupdate(), "Tailscale auto-update: on (set)")
        self.assertEqual(self.sets(), [["/usr/bin/tailscale", "set", "--auto-update"]])
        self.assertTrue(tune.check_tailscale_autoupdate()[0]["ok"])
        self.assertEqual(tune.apply_tailscale_autoupdate(), "Tailscale auto-update: on")   # nothing run again
        self.assertEqual(len(self.sets()), 1)
        self.assertFalse([c for c in self.cmds if "restart" in c or "systemctl" in c[0]])   # never restarts it

    def test_refused_is_reported(self):
        self.set_rc = 1
        self.assertIn("refused it: auto-updates are not supported", tune.apply_tailscale_autoupdate())
        self.assertFalse(tune.check_tailscale_autoupdate()[0]["ok"])

    def test_off_switch(self):
        self.setting["TUNE_TAILSCALE_AUTOUPDATE"] = "off"
        self.assertIn("left alone", tune.apply_tailscale_autoupdate())
        self.assertEqual(tune.check_tailscale_autoupdate(), [])
        self.assertEqual(self.sets(), [])

    def test_skipped_quietly_without_tailscale_or_sign_in(self):
        self.prefs["LoggedOut"] = True
        self.assertIn("skipped", tune.apply_tailscale_autoupdate())
        self.assertEqual(tune.check_tailscale_autoupdate(), [])
        tune.shutil_which = lambda name: None
        self.assertIn("skipped", tune.apply_tailscale_autoupdate())
        self.assertEqual(tune.check_tailscale_autoupdate(), [])
        self.assertEqual(self.sets(), [])

if __name__ == "__main__":
    unittest.main()
