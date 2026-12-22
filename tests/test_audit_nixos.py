"""The security audit on NixOS. Files the configuration writes change with every update, an old system kept on the
same disk has setuid programs of its own, and there is no unattended-upgrades: each was reported as a finding.
    python3 -m unittest tests.test_audit_nixos -v"""

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbaudit  # noqa: E402


class NixOS(unittest.TestCase):
    def setUp(self):
        self.a = sbaudit.Audit({})
        self.a.baseline = {}
        p = mock.patch.object(sbaudit.distro, "current", return_value="nixos")
        p.start()
        self.addCleanup(p.stop)

    def ids(self):
        return [f["id"].split(":")[0] for f in self.a.findings]

    def test_updates_come_from_treehouse(self):
        with mock.patch.object(sbaudit.distro, "nixos_reboot_required", return_value=None):
            self.a.check_updates()
            self.assertEqual(self.ids(), [])
            self.a.cfg = {"AUTO_UPDATE": "0"}
            self.a.check_updates()
            self.assertEqual(self.ids(), ["unattended"])

    def test_old_packages_and_a_held_update_are_reported(self):
        import json
        import time
        with tempfile.TemporaryDirectory() as d, mock.patch.object(sbaudit, "NIXOS_LOCK", os.path.join(d, "lock")), \
                mock.patch.object(sbaudit.sb, "STATE_DIR", d), \
                mock.patch.object(sbaudit.distro, "nixos_reboot_required", return_value=None):
            for days, want in ((5, []), (30, ["packages-old"])):
                self.a.findings = []
                with open(sbaudit.NIXOS_LOCK, "w") as f:
                    json.dump({"nodes": {"nixpkgs": {"locked": {"repo": "nixpkgs", "lastModified": time.time() - days * 86400}},
                                         "treehouse": {"locked": {"repo": "treehouse", "lastModified": time.time()}}}}, f)
                self.a.check_updates()
                self.assertEqual(self.ids(), want)
            self.a.findings = []
            for night in range(3):
                sbaudit.sbrecovery.note_wait(d, "update", "why", "fix", 1_800_000_000 + night * 86400)
            self.a.check_updates()
            self.assertIn("waiting", self.ids())

    def test_a_kernel_waiting_for_a_reboot_is_reported(self):
        with mock.patch.object(sbaudit.distro, "nixos_reboot_required", return_value=5.0):
            self.a.check_updates()
        self.assertEqual(self.ids(), ["reboot"])

    def test_only_files_outside_the_configuration_are_watched(self):
        with tempfile.TemporaryDirectory() as d:
            by_hand, moved = os.path.join(d, "by-hand.service"), os.path.join(d, "moved.service")
            open(by_hand, "w").close()
            os.symlink("/nix/store/x-unit/moved.service", moved)
            generated = os.path.join(d, "generated.service")
            os.symlink("/nix/store/x-unit/generated.service", generated)
            self.a.baseline = {"watched": {moved: "written by the old system"}}
            real = os.path.isfile
            with mock.patch.object(sbaudit, "WATCHED", [d + "/*.service"]), \
                    mock.patch.object(sbaudit.os.path, "isfile", lambda p: str(p).startswith(d) or real(p)):
                self.a.check_watched()
            self.assertEqual([f["title"] for f in self.a.findings], [f"new since last audit: {by_hand}"])
            self.assertEqual(list(self.a.new_baseline["watched"]), [by_hand])

    def test_no_setuid_search_where_setuid_means_nothing(self):
        mounts = "/dev/sda2 / ext4 rw 0 0\n/dev/sda2 /old-os ext4 rw,nosuid,noatime 0 0\n/dev/sda2 /home ext4 rw 0 0\n"
        seen = []
        with mock.patch.object(sbaudit, "read", return_value=mounts), \
                mock.patch.object(sbaudit, "run", lambda cmd, **k: seen.append(cmd) or (0, "")):
            self.a.check_setuid()
        pruned = seen[0][:seen[0].index("-prune")]
        self.assertIn("/old-os", pruned)
        self.assertIn("/nix/store", pruned)
        self.assertNotIn("/home", pruned)


if __name__ == "__main__":
    unittest.main()
