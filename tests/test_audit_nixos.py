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
from test_federation import fake_key  # noqa: E402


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
            for days, want in ((3, []), (20, ["unattended"])):   # off is a choice; nobody updating is the finding
                with mock.patch.object(sbaudit, "system_days", lambda: days):
                    self.a.check_updates()
                self.assertEqual(self.ids(), want)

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

    def test_an_empty_preload_file_is_no_finding(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "ld.so.preload")
            real = os.lstat

            def lstat(p, uid=0, **k):
                st = real(p, **k)
                return os.stat_result((*st[:4], uid, *st[5:])) if p == path else st
            for text, mode, uid, want in (("", 0o644, 0, []), ("/tmp/x.so\n", 0o644, 0, ["watched"]),
                                          ("", 0o666, 0, ["watched"]), ("", 0o644, 1000, ["watched"])):
                with open(path, "w") as f:
                    f.write(text)
                os.chmod(path, mode)
                self.a.findings, self.a.baseline = [], {"watched": {}}
                with mock.patch.object(sbaudit, "WATCHED", [path]), mock.patch.object(sbaudit, "PRELOAD", path), \
                        mock.patch.object(sbaudit.os, "lstat", lambda p, **k: lstat(p, uid, **k)):
                    self.a.check_watched()
                self.assertEqual(self.ids(), want, (text, oct(mode), uid))

    def test_what_the_configuration_wrote_is_no_finding(self):
        rule = "ada ALL=(ALL:ALL) NOPASSWD: ALL"
        for static, want in ((rule, []), ("something else", ["nopasswd"])):
            self.a.findings = []
            with mock.patch.object(sbaudit, "read", lambda p: rule if p == "/etc/sudoers" else None), \
                    mock.patch.object(sbaudit, "sha", lambda p: {"/etc/static/sudoers": static}.get(p, rule)), \
                    mock.patch.object(sbaudit.glob, "glob", lambda p: []), mock.patch.object(sbaudit.pwd, "getpwall", lambda: []), \
                    mock.patch.dict(self.a.cfg, sbaudit.sb.DEFAULTS):
                self.a.check_accounts()
            self.assertEqual([i for i in self.ids() if i != "privgroup"], want)

    def test_another_systems_files_are_one_finding_and_only_when_accounts_reach_them(self):
        with tempfile.TemporaryDirectory() as d:
            copy = os.path.join(d, "backup", "oakbox")
            for sub in ("usr/bin", "etc"):
                os.makedirs(os.path.join(copy, sub))
            open(os.path.join(copy, "etc", "passwd"), "w").close()
            rows = [f"0 0 4755 {copy}/usr/bin/{n}" for n in ("su", "mount", "passwd")]
            rows += [f"1000 1000 4755 {d}/mine", f"0 0 4755 {d}/planted"]
            self.a.baseline = {"setuid": {}}
            planted = "suidhome" if d.startswith("/tmp/") else "suidnew"
            for shut, want in ((False, ["suidcopy", planted]), (True, [])):
                self.a.findings = []
                with mock.patch.object(sbaudit, "run", lambda cmd, **k: (0, "\n".join(rows) + "\n")), \
                        mock.patch.object(sbaudit, "out_of_reach", lambda p, seen: shut), \
                        mock.patch.object(sbaudit, "nosuid_mounts", lambda: []):
                    self.a.check_setuid()
                self.assertEqual(self.ids(), want)
            self.assertEqual(sbaudit.other_system(f"{copy}/usr/bin/su", {}), copy)
            self.assertEqual(sbaudit.other_system(f"{d}/mine", {}), "")
        self.assertFalse(sbaudit.out_of_reach("/usr/bin/env", {}))

    def test_a_root_only_folder_above_puts_a_file_out_of_reach(self):
        def st(path):
            return type("S", (), {"st_uid": 0, "st_gid": 0, "st_mode": 0o40700 if path == "/srv/keep" else 0o40755})()
        with mock.patch.object(sbaudit.os, "stat", st):
            self.assertTrue(sbaudit.out_of_reach("/srv/keep/oakbox/usr/bin/su", {}))
            self.assertFalse(sbaudit.out_of_reach("/srv/other/su", {}))

    def test_a_friends_own_key_is_theirs(self):
        people = [type("P", (), {"pw_name": n, "pw_uid": u, "pw_dir": f"/home/{n}", "pw_shell": "/bin/bash"})()
                  for n, u in (("ada", 1000), ("bob", 2001))]
        self.a.cfg = dict(sbaudit.sb.DEFAULTS)
        self.a.baseline = {"keys": {}}
        with mock.patch.object(sbaudit.pwd, "getpwall", lambda: people), mock.patch.object(sbaudit, "from_config", lambda p: False), \
                mock.patch.object(sbaudit, "read", lambda p: "ssh-ed25519 AAAAexamplekey x" if p.endswith("authorized_keys") else None):
            self.a.check_keys()
        self.assertEqual([f["title"] for f in self.a.findings], ["new SSH key(s) in /home/ada/.ssh/authorized_keys since last audit"])

    def keys_found(self, lines, baseline, cfg=None, docs=None):
        """Titles of what the key check says about ada's file (the owner account) with these lines."""
        ada = type("P", (), {"pw_name": "ada", "pw_uid": 1000, "pw_dir": "/home/ada", "pw_shell": "/bin/bash"})()
        self.a.cfg, self.a.findings, self.a.baseline = {**sbaudit.sb.DEFAULTS, **(cfg or {})}, [], baseline
        with mock.patch.object(sbaudit.pwd, "getpwall", lambda: [ada]), mock.patch.object(sbaudit, "from_config", lambda p: False), \
                mock.patch.object(sbaudit.sb, "owner_account", lambda c: ada), \
                mock.patch.object(sbaudit.sb, "read_json", lambda p, d=None: {"docs": docs or {}}), \
                mock.patch.object(sbaudit, "read", lambda p: "\n".join(lines) if p.endswith("authorized_keys") else None):
            self.a.check_keys()
        return self.ids()

    def test_a_key_with_a_known_keys_label_is_new(self):
        mine, other = (f"{fake_key(n)} ada@birchbox fleet" for n in ("mine", "other"))
        self.assertEqual(self.keys_found([mine], {}), [])
        base = self.a.new_baseline
        self.assertEqual(self.keys_found([mine], base), [])
        self.assertEqual(self.keys_found([mine, other], base), ["newkey"])
        limited = 'command="/bin/true" ' + mine
        self.assertEqual(self.keys_found([limited], {}), [])
        self.assertEqual(self.keys_found([mine], self.a.new_baseline), ["newkey"])   # its restriction went away
        old = {"keys": {"/home/ada/.ssh/authorized_keys": [mine.split()[-2][-12:]]}}   # saved before whole lines counted
        self.assertEqual(self.keys_found([mine], old), [])
        self.assertEqual(self.keys_found([mine, fake_key("third") + " eve"], old), ["newkey"])

    def test_a_linked_machines_own_key_is_known(self):
        import time
        now, key = time.time(), fake_key("oak") + " ada@oakbox"
        cfg = {"BOXES": "birchbox=100.64.0.1 oakbox=100.64.0.2"}
        doc = {"ts": now, "owner_keys": [sbaudit.sbfed.key_print(key)]}
        base = {"key_lines": {}}
        self.assertEqual(self.keys_found([key], base, cfg, {"oakbox": doc}), [])
        for why, c, docs, lines in (
                ("another key with its label", cfg, {"oakbox": doc}, [key, fake_key("eve") + " ada@oakbox"]),
                ("not a linked machine", {"BOXES": ""}, {"oakbox": doc}, [key]),
                ("a machine that went silent", cfg, {"oakbox": {**doc, "ts": now - 30 * 86400}}, [key]),
                ("a roster without keys", cfg, {"oakbox": {"ts": now}}, [key]),
                ("the key with options", cfg, {"oakbox": doc}, ['command="/bin/sh" ' + key])):
            with self.subTest(why):
                self.assertEqual(self.keys_found(lines, base, c, docs), ["newkey"])

    def test_a_weekly_finding_is_looked_at_again(self):
        with tempfile.NamedTemporaryFile() as f:
            os.chmod(f.name, 0o4755)
            ids = [{"id": f"suidnew:{f.name}:0:4755"}, {"id": f"worldw:{f.name}"}, {"id": "watched:/etc/x:1"}, {"id": "suidnew:/gone:0:4755"}]
            self.assertEqual([sbaudit.still_there(x) for x in ids], [True, False, False, False])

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
