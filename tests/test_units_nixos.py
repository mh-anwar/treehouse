"""Where treehouse's systemd units live and how they are enabled (lib/sbunits.py): unchanged on Debian/Arch
(/etc/systemd/system + systemctl enable), drop-in enabling in /etc/systemd/system.attached on NixOS. No root:
a temporary directory stands in for the unit directory and systemctl is recorded, not run."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(__file__))
import sbtestenv  # noqa: E402,F401

LIB = Path(__file__).resolve().parents[1] / "lib"
sys.path.insert(0, str(LIB))
import sbunits  # noqa: E402


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")


TIMER = "[Unit]\nDescription=t\n[Timer]\nOnCalendar=daily\n[Install]\nWantedBy=timers.target\n"
SERVICE = ("[Unit]\nDescription=s\n[Service]\nExecStart=/bin/true\n"
           "[Install]\nWantedBy=multi-user.target graphical.target\nRequiredBy=foo.target\n")


class Classic(unittest.TestCase):
    def test_debian_and_arch_unchanged(self):
        for fam in ("debian", "arch", "unknown"):
            self.assertEqual(sbunits.unit_dir(fam), sbunits.ETC)
            rec = Recorder()
            sbunits.enable(["a.timer", "b.service"], now=True, fam=fam, run=rec)
            sbunits.disable(["a.timer"], fam=fam, run=rec)
            self.assertEqual(rec.calls, [["systemctl", "enable", "--now", "a.timer", "b.service"],
                                         ["systemctl", "disable", "a.timer"]])


class NixOS(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        Path(self.base, "sharedbox-tick.timer").write_text(TIMER)
        Path(self.base, "sharedbox-web.service").write_text(SERVICE)
        Path(self.base, "sharedbox-wifi@.service").write_text(SERVICE)

    def tearDown(self):
        self.tmp.cleanup()

    def test_unit_dir(self):
        self.assertEqual(sbunits.unit_dir("nixos"), sbunits.ATTACHED)
        self.assertEqual(sbtestenv.REAL_UNIT_DIRS, ("/etc/systemd/system", "/etc/systemd/system.attached"))

    def test_enable_writes_wants_dropins_for_every_install_target(self):
        rec = Recorder()
        rc = sbunits.enable(["sharedbox-tick.timer", "sharedbox-web.service"], now=True, fam="nixos",
                            base=self.base, run=rec)
        self.assertEqual(rc, 0)
        d = Path(self.base, "timers.target.d", "50-sharedbox-enable-sharedbox-tick.timer.conf")
        self.assertIn("Wants=sharedbox-tick.timer", d.read_text())
        for t in ("multi-user.target", "graphical.target", "foo.target"):
            self.assertTrue(Path(self.base, f"{t}.d", "50-sharedbox-enable-sharedbox-web.service.conf").exists(), t)
        self.assertEqual(rec.calls, [["systemctl", "daemon-reload"],
                                     ["systemctl", "start", "sharedbox-tick.timer", "sharedbox-web.service"]])
        self.assertTrue(sbunits.is_enabled("sharedbox-tick.timer", fam="nixos", base=self.base, run=rec))
        self.assertFalse(sbunits.is_enabled("sharedbox-wifi@wlan0.service", fam="nixos", base=self.base, run=rec))

    def test_template_instances_use_the_template_file(self):
        sbunits.enable(["sharedbox-wifi@wlan0.service"], fam="nixos", base=self.base, run=Recorder())
        self.assertTrue(Path(self.base, "multi-user.target.d",
                             "50-sharedbox-enable-sharedbox-wifi@wlan0.service.conf").exists())

    def test_disable_removes_dropins_and_empty_dirs(self):
        sbunits.enable(["sharedbox-tick.timer"], fam="nixos", base=self.base, run=Recorder())
        rec = Recorder()
        sbunits.disable(["sharedbox-tick.timer"], now=True, fam="nixos", base=self.base, run=rec)
        self.assertFalse(Path(self.base, "timers.target.d").exists())
        self.assertFalse(sbunits.is_enabled("sharedbox-tick.timer", fam="nixos", base=self.base, run=rec))
        self.assertIn(["systemctl", "daemon-reload"], rec.calls)
        self.assertIn(["systemctl", "stop", "sharedbox-tick.timer"], rec.calls)

    def test_units_the_system_provides_go_to_systemctl(self):
        rec = Recorder()
        sbunits.enable(["earlyoom.service", "sharedbox-tick.timer"], fam="nixos", base=self.base, run=rec)
        self.assertEqual(rec.calls[0], ["systemctl", "enable", "earlyoom.service"])
        self.assertFalse(Path(self.base, "multi-user.target.d", "50-sharedbox-enable-earlyoom.service.conf").exists())

    def test_no_install_section_defaults_to_multi_user(self):
        Path(self.base, "bare.service").write_text("[Service]\nExecStart=/bin/true\n")
        sbunits.enable(["bare.service"], fam="nixos", base=self.base, run=Recorder())
        self.assertTrue(Path(self.base, "multi-user.target.d", "50-sharedbox-enable-bare.service.conf").exists())

    def test_enable_is_idempotent(self):
        for _ in range(2):
            sbunits.enable(["sharedbox-tick.timer"], fam="nixos", base=self.base, run=Recorder())
        self.assertEqual(os.listdir(Path(self.base, "timers.target.d")),
                         ["50-sharedbox-enable-sharedbox-tick.timer.conf"])


if __name__ == "__main__":
    unittest.main()
