"""The sshd check reads `sshd -T` both ways it is printed: lowercase keys (older OpenSSH) and keys as written in
sshd_config (newer OpenSSH). Reading only lowercase made every check miss on newer OpenSSH and reported a safe
PermitRootLogin as "PermitRootLogin=None", a false high finding.
    python3 -m unittest tests.test_audit_sshd -v"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbaudit  # noqa: E402

SAFE = ["PermitRootLogin prohibit-password", "PasswordAuthentication no", "KbdInteractiveAuthentication no",
        "AllowGroups ssh-users", "X11Forwarding no", "PermitTunnel no", "MaxAuthTries 3"]


class Sshd(unittest.TestCase):
    people, keys = [], {}

    def ids(self, lines):
        a = sbaudit.Audit({})
        with mock.patch.object(sbaudit, "run", return_value=(0, "\n".join(lines) + "\n")), \
                mock.patch.object(sbaudit.pwd, "getpwall", lambda: self.people), \
                mock.patch.object(sbaudit, "read", lambda p: self.keys.get(p)):
            a.check_sshd()
        return {f["id"]: f for f in a.findings}

    def test_both_spellings_read_the_same(self):
        self.assertEqual(set(self.ids(SAFE)), set())
        self.assertEqual(set(self.ids([line.lower() for line in SAFE])), set())

    def test_no_group_list_matters_only_for_a_service_account_that_can_log_in(self):
        lines = [x for x in SAFE if not x.startswith("AllowGroups")]
        self.assertEqual(set(self.ids(lines)), set())
        self.people = [type("P", (), {"pw_name": n, "pw_uid": 400, "pw_dir": f"/var/{n}", "pw_shell": "/bin/sh"})()
                       for n in ("builder", "app")]
        self.keys = {"/var/builder/.ssh/authorized_keys": 'from="100.64.0.1",restrict ssh-ed25519 AAAA x',
                     "/var/app/.ssh/authorized_keys": "ssh-ed25519 AAAA x"}
        self.assertEqual(set(self.ids(lines)), {"sshd:service:app"})

    def test_unsafe_values_still_found_in_either_spelling(self):
        bad = ["PermitRootLogin yes", "PasswordAuthentication yes"]
        for lines in (bad, [line.lower() for line in bad]):
            got = self.ids(lines)
            self.assertIn("sshd:password", got)
            self.assertEqual(got["sshd:root"]["title"], "sshd PermitRootLogin=yes")


if __name__ == "__main__":
    unittest.main()
