"""Root-side safety: removing a friend with "keep a copy" deletes nothing if the copy fails, and a policy-rc.d
left by a cut-off package install is cleaned up (only ours). Stdlib only; no root (every command is faked)."""

import importlib.machinery
import importlib.util
import os
import pwd
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)

_loader = importlib.machinery.SourceFileLoader("sbadmin_fr", os.path.join(ROOT, "lib", "sharedbox-admin"))
adm = importlib.util.module_from_spec(importlib.util.spec_from_loader("sbadmin_fr", _loader))
_loader.exec_module(adm)


class ArchiveFirst(unittest.TestCase):
    def remove(self, tar_rc, status="active"):
        state = tempfile.mkdtemp()
        pw = pwd.struct_passwd(("amy", "x", 4321, 4321, "", "/home/amy", "/bin/bash"))
        calls = []

        def fake_run(cmd, check=True, **kw):
            calls.append(cmd[0])
            if cmd[0] == "tar":
                open(cmd[cmd.index("-czf") + 1], "w").close()
                return subprocess.CompletedProcess(cmd, tar_rc, "", "tar: /home/amy: Cannot open")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(adm, "friend_record", lambda cfg, n, **kw: ({"users": {}}, {"uid": 4321, "status": status})), \
                mock.patch.object(adm.pwd, "getpwnam", lambda n: pw), \
                mock.patch.object(adm, "run", fake_run), \
                mock.patch.object(adm, "stop_everything", lambda n: None), \
                mock.patch.object(adm, "kill_stragglers", lambda n: None), \
                mock.patch.object(adm, "remove_dropins", lambda uid: None), \
                mock.patch.object(adm, "daemon_reload", lambda: None), \
                mock.patch.object(adm.sb, "STATE_DIR", state):
            try:
                adm.friend_remove({"SSH_GROUP": "sshusers"}, "amy", archive=True)
                err = None
            except adm.FriendError as e:
                err = str(e)
        return calls, err, os.listdir(os.path.join(state, "archive"))

    def test_failed_copy_deletes_nothing(self):
        calls, err, left = self.remove(2)
        self.assertIn("was not removed", err)
        self.assertNotIn("userdel", calls)
        self.assertEqual(left, [])                                   # the broken half-copy is gone
        self.assertEqual(calls.count("gpasswd"), 2)                  # taken out of the SSH group, then put back

    def test_failed_copy_keeps_a_suspended_account_out(self):
        calls, err, _left = self.remove(2, status="suspended")
        self.assertIn("was not removed", err)
        self.assertEqual(calls.count("gpasswd"), 1)                  # taken out, not put back

    def test_file_changed_while_copying_still_counts(self):
        calls, _err, left = self.remove(1)
        self.assertIn("userdel", calls)
        self.assertEqual(len(left), 1)


class PolicyRcD(unittest.TestCase):
    def test_only_our_leftover_goes(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "policy-rc.d")
        with open(p, "w") as f:
            f.write(adm.sb.POLICY_RC_D_BODY)
        self.assertTrue(adm.sb.remove_stale_policy_rc_d(p))
        self.assertFalse(os.path.exists(p))
        with open(p, "w") as f:
            f.write("#!/bin/sh\nexit 101\n")          # someone else's (a chroot, a container build): kept
        self.assertFalse(adm.sb.remove_stale_policy_rc_d(p))
        self.assertTrue(os.path.exists(p))


if __name__ == "__main__":
    unittest.main()
