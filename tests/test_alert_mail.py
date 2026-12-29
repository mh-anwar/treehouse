"""Owner notification retries with a local fake SMTP transport."""
import os
import smtplib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401
import sbcommon as sb  # noqa: E402
import sbmail  # noqa: E402


class Retry(unittest.TestCase):
    def setUp(self):
        d = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(sb, "STATE_DIR", d))
        self.enterContext(mock.patch.object(sbmail.time, "time", return_value=1000))
        self.send = self.enterContext(mock.patch.object(sbmail, "_send", side_effect=TimeoutError("network")))
        self.path = os.path.join(d, "pending-alert-mail.json")
        self.cfg = {"MAIL_TO": "alerts@example.org", "SMTP_HOST": "smtp.example.org", "SMTP_PASSWORD_FILE": d + "/password"}
        with open(self.cfg["SMTP_PASSWORD_FILE"], "w") as f:
            f.write("never-persisted")

    def fail(self, **kwargs):
        with self.assertRaises(OSError):
            sbmail.send(self.cfg, "Drive unavailable", "Check the inbox", retry=True, **kwargs)

    def test_transient_retry_has_stable_message_id_backoff_and_no_password(self):
        self.fail()
        mid = self.send.call_args.args[5]
        self.fail()
        self.assertEqual(len(sb.read_json(self.path)), 1)
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        with open(self.path) as f:
            self.assertNotIn("never-persisted", f.read())
        self.send.reset_mock()
        sbmail.retry_due(self.cfg, 1059)
        self.send.assert_not_called()
        sbmail.retry_due(self.cfg, 1060)
        self.send.side_effect = None
        sbmail.retry_due(self.cfg, 1179)
        self.send.assert_called_once()
        sbmail.retry_due(self.cfg, 1180)
        sbmail.retry_due(self.cfg, 1900)
        self.assertEqual([c.args[5] for c in self.send.call_args_list], [mid, mid])
        self.assertEqual(sb.read_json(self.path), [])

    def test_permanent_or_personal_mail_is_not_queued(self):
        self.fail(to="someone@example.org")
        self.send.side_effect = smtplib.SMTPResponseException(550, b"refused")
        self.fail()
        self.assertFalse(os.path.exists(self.path))

    def test_expired_or_redirected_mail_is_never_sent(self):
        for now, cfg in [(1060, dict(self.cfg, MAIL_TO="other@example.org")), (1000 + sbmail.MAX_AGE, self.cfg)]:
            self.fail()
            self.send.reset_mock()
            sbmail.retry_due(cfg, now)
            self.send.assert_not_called()
            self.assertEqual(sb.read_json(self.path), [])
