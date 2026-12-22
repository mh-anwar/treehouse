"""sbdistro: telling NixOS apart, a restart needed for the system profile's kernel, and the switch that counts as
busy. No root."""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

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

    def test_anything_else_is_other(self):
        self.assertEqual(sbdistro.family({"ID": "ubuntu"}), "other")
        self.assertEqual(sbdistro.family({}), "other")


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

    def test_new_docker_needs_reboot(self):
        """A switch leaves the running Docker alone, so a new one is only used after a restart."""
        a = make_system(self.root, "sys-a", "k1", "i1", "m1")
        b = make_system(self.root, "sys-b", "k1", "i1", "m1")
        for s, v in ((a, "docker-1"), (b, "docker-2")):
            os.makedirs(os.path.join(s, "sw", "bin"))
            real = os.path.join(self.root, v)
            open(real, "w").close()
            os.symlink(real, os.path.join(s, "sw", "bin", "docker"))
        self.assertIsNotNone(sbdistro.nixos_reboot_required(self.link("booted", a), self.link("profile", b)))

    def test_the_version_is_what_runs_not_what_the_last_update_wrote(self):
        system = os.path.join(self.root, "running")
        os.makedirs(os.path.join(system, "etc", "treehouse"))
        with open(os.path.join(system, "etc", "treehouse", "version"), "w") as f:
            f.write("abc1234\n")
        v = lambda up, s=system: sbdistro.running_version(up, s)  # noqa: E731
        self.assertEqual(v({"commit": "0123456789ab", "commit_full": "0123456789ab" + "c" * 28}), "abc1234")   # by hand since
        self.assertEqual(v({"commit_full": "abc1234" + "d" * 33}), "abc1234" + "d" * 33)
        self.assertEqual(v({}), "abc1234")
        self.assertEqual(v({"commit": "0123456789ab"}, os.path.join(self.root, "none")), "0123456789ab")

    def test_missing_paths_mean_unknown(self):
        self.assertIsNone(sbdistro.nixos_reboot_required(os.path.join(self.root, "nope"),
                                                         os.path.join(self.root, "nope2")))


class PackageManagerBusy(unittest.TestCase):
    def test_nixos_switch_counts_as_busy(self):
        self.assertIn("nixos-rebuild", sbcommon.PKG_COMMS)
        # /proc/PID/comm is cut at 15 characters
        self.assertIn("switch-to-configuration"[:15], sbcommon.PKG_COMMS)


if __name__ == "__main__":
    unittest.main()
