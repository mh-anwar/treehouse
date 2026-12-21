"""The "nixos" distro family (sbdistro): detection, reboot-required from the system profile, no package
installs (a clear message instead), auto-update status and the package-manager-busy list. No root."""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))
import sbtestenv  # noqa: E402,F401

LIB = Path(__file__).resolve().parents[1] / "lib"
sys.path.insert(0, str(LIB))
import sbcommon  # noqa: E402
import sbdistro  # noqa: E402


def make_system(root, name, kernel, initrd, modules):
    d = Path(root) / "store" / name
    d.mkdir(parents=True)
    for part, target in (("kernel", kernel), ("initrd", initrd), ("kernel-modules", modules)):
        t = Path(root) / "store" / target
        t.mkdir(parents=True, exist_ok=True)
        (d / part).symlink_to(t)
    return d


class Family(unittest.TestCase):
    def test_detected_from_id(self):
        self.assertEqual(sbdistro.family({"ID": "nixos", "PRETTY_NAME": "NixOS 26.11 (Zokor)"}), "nixos")

    def test_others_unchanged(self):
        self.assertEqual(sbdistro.family({"ID": "ubuntu"}), "debian")
        self.assertEqual(sbdistro.family({"ID": "cachyos", "ID_LIKE": "arch"}), "arch")
        self.assertEqual(sbdistro.family({"ID": "plan9"}), "unknown")

    def test_package_changes_say_where_packages_come_from(self):
        with patch.object(sbdistro, "current", return_value="nixos"):
            with self.assertRaises(sbdistro.Unsupported) as e:
                sbdistro.install(["ripgrep"], fam="nixos")
        self.assertIn("NixOS configuration", str(e.exception))
        self.assertIn("environment.systemPackages", str(e.exception))

    def test_no_package_history_and_sshd_unit(self):
        self.assertEqual(sbdistro.package_history(0, fam="nixos"), [])
        with patch.object(sbdistro, "current", return_value="nixos"):
            self.assertEqual(sbdistro.sshd_unit(), "sshd")
        self.assertIsNone(sbdistro.package_manager("nixos"))


class RebootRequired(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def link(self, name, target):
        p = Path(self.root) / name
        p.symlink_to(target)
        return str(p)

    def test_same_kernel_initrd_modules_needs_no_reboot(self):
        a = make_system(self.root, "sys-a", "k1", "i1", "m1")
        b = make_system(self.root, "sys-b", "k1", "i1", "m1")   # e.g. only a package changed
        self.assertIsNone(sbdistro.nixos_reboot_required(self.link("booted", a), self.link("profile", b)))

    def test_new_kernel_needs_reboot_with_age(self):
        a = make_system(self.root, "sys-a", "k1", "i1", "m1")
        b = make_system(self.root, "sys-b", "k2", "i1", "m2")
        profile = self.link("profile", b)
        old = time.time() - 2 * 86400
        os.utime(profile, (old, old), follow_symlinks=False)
        days = sbdistro.nixos_reboot_required(self.link("booted", a), profile)
        self.assertIsNotNone(days)
        self.assertAlmostEqual(days, 2.0, delta=0.1)

    def test_new_initrd_alone_needs_reboot(self):
        a = make_system(self.root, "sys-a", "k1", "i1", "m1")
        b = make_system(self.root, "sys-b", "k1", "i2", "m1")
        self.assertIsNotNone(sbdistro.nixos_reboot_required(self.link("booted", a), self.link("profile", b)))

    def test_missing_paths_mean_unknown(self):
        self.assertIsNone(sbdistro.nixos_reboot_required(os.path.join(self.root, "nope"),
                                                         os.path.join(self.root, "nope2")))

    def test_reboot_required_dispatches(self):
        with patch.object(sbdistro, "nixos_reboot_required", return_value=1.5) as m:
            self.assertEqual(sbdistro.reboot_required(fam="nixos"), 1.5)
            m.assert_called_once()


class PackageManagerBusy(unittest.TestCase):
    def test_nixos_switch_counts_as_busy(self):
        self.assertIn("nixos-rebuild", sbcommon.PKG_COMMS)
        # /proc/PID/comm is cut at 15 characters
        self.assertIn("switch-to-configuration"[:15], sbcommon.PKG_COMMS)


if __name__ == "__main__":
    unittest.main()
