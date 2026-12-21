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
    def ids(self, lines):
        a = sbaudit.Audit({})
        with mock.patch.object(sbaudit, "run", return_value=(0, "\n".join(lines) + "\n")):
            a.check_sshd()
        return {f["id"]: f for f in a.findings}

    def test_both_spellings_read_the_same(self):
        self.assertEqual(set(self.ids(SAFE)), {"sshd:rootkey"})
        self.assertEqual(set(self.ids([line.lower() for line in SAFE])), {"sshd:rootkey"})

    def test_unsafe_values_still_found_in_either_spelling(self):
        bad = ["PermitRootLogin yes", "PasswordAuthentication yes"]
        for lines in (bad, [line.lower() for line in bad]):
            got = self.ids(lines)
            self.assertIn("sshd:password", got)
            self.assertEqual(got["sshd:root"]["title"], "sshd PermitRootLogin=yes")


if __name__ == "__main__":
    unittest.main()
