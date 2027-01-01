"""The weekly health report and hourly alerts never fail because email isn't set up: they go to the owner account's inbox
(box msg, pushed by the Telegram bot), else only to the log, and the unit exits 0.
    python3 -m unittest tests.test_health_fallback -v"""

import contextlib
import functools
import importlib.machinery
import importlib.util
import io
import json
import os
import pwd
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbmsg  # noqa: E402

_loader = importlib.machinery.SourceFileLoader("sbhealth_fb", os.path.join(sbtestenv.LIB, "sharedbox-health"))
health = importlib.util.module_from_spec(importlib.util.spec_from_loader("sbhealth_fb", _loader))
_loader.exec_module(health)

NO_MAIL = {"MAIL_TO": "", "SMTP_HOST": "smtp.gmail.com", "SMTP_PASSWORD_FILE": "/nonexistent"}


class Retention(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.metrics = root / "metrics.jsonl"
        self.enterContext(mock.patch.multiple(health, METRICS=str(self.metrics), SAMPLE_STATE=str(root / "state")))

    def finish(self, now):
        previous = health.sb.read_json(health.SAMPLE_STATE, {}).get("hour")
        health.finish_sample(now, {"hour": now // 3600}, previous)

    def test_delayed_timer_restarts_and_clock_reset(self):
        now = 20 * 86400 + 3 * 3600
        boundary = b'{ "ts": %d }\n' % (now - health.KEEP)
        recent = b'{"ts":%d}\n' % now
        self.metrics.write_bytes(b'{"ts":1}\n' + boundary + recent)
        self.metrics.chmod(0o600)
        health.sb.write_json(health.SAMPLE_STATE, {"hour": now // 3600 - 4})  # pre-upgrade state
        self.finish(now)
        self.assertEqual(self.metrics.read_bytes(), boundary + recent)
        self.assertEqual(self.metrics.stat().st_mode & 0o777, 0o600)
        with mock.patch.object(os.path, "getsize", return_value=25 << 20):
            self.finish(now + 60)  # now expired, still kept until the next daily pass
            self.assertEqual(self.metrics.read_bytes(), boundary + recent)
            self.finish(now - 86400)
            self.finish(now + 120)
        self.assertEqual(self.metrics.read_bytes(), recent)

    def test_partial_read_never_replaces_history_or_retries_every_minute(self):
        now = 20 * 86400
        history = b'{"ts":1}\n{"ts":%d}\n' % now
        self.metrics.write_bytes(history)
        with self.metrics.open("rb") as src, mock.patch.object(health, "open", return_value=src, create=True), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            src.readline = mock.Mock(side_effect=[src.readline(), OSError("read failed")])
            self.finish(now)
        self.assertIn("read failed", errors.getvalue())
        self.finish(now + 60)
        self.assertEqual(self.metrics.read_bytes(), history)
        self.assertEqual(sorted(os.listdir(self.metrics.parent)), ["metrics.jsonl", "state"])
        self.finish(now + 86400)
        self.assertEqual(self.metrics.read_bytes(), b'{"ts":%d}\n' % now)


class Fallback(unittest.TestCase):
    def setUp(self):
        self.mail = self.enterContext(tempfile.TemporaryDirectory(prefix="sbmail-"))
        self.me = pwd.getpwuid(os.getuid())
        delivery = functools.partial(sbmsg.deliver_system, root=self.mail, as_root=False)
        self.enterContext(mock.patch.object(sbmsg, "deliver_system", delivery))

    def inbox(self):
        d = os.path.join(self.mail, self.me.pw_name)
        out = []
        for n in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            if n.endswith(".json"):
                with open(os.path.join(d, n)) as f:
                    out.append(json.load(f))
        return out

    def run_deliver(self, cfg, owner, **kw):
        out = io.StringIO()
        with mock.patch.object(health.sb, "owner_account", return_value=owner), contextlib.redirect_stdout(out):
            where = health.deliver(cfg, "🟡 weekly health: needs a look (1 issue)", "== Verdict ==\nthe text",
                                   "<p>page</p>", **kw)
        return where, out.getvalue()

    def test_no_email_goes_to_owner_inbox(self):
        with mock.patch.object(health.sbmail, "send") as send:
            where, out = self.run_deliver(NO_MAIL, self.me, level="high", summary="- disk getting full")
        send.assert_not_called()
        self.assertEqual(where, "inbox")
        msgs = self.inbox()
        self.assertEqual(len(msgs), 1)
        m = msgs[0]
        self.assertEqual(m["from"], sbmsg.SYSTEM_SENDER)
        self.assertEqual(m["level"], "high")
        self.assertIn("weekly health: needs a look", m["title"])
        self.assertNotIn("🟡", m["title"])
        self.assertIn("disk getting full", m["brief"]["context"])
        self.assertIn("email isn't set up", m["brief"]["context"])
        self.assertIn("the text", m["brief"]["report"])
        self.assertIn("the text", out)  # and in the log

    def test_no_owner_goes_to_log_only(self):
        where, out = self.run_deliver(NO_MAIL, None)
        self.assertEqual(where, "log")
        self.assertEqual(self.inbox(), [])
        self.assertIn("written to the log only", out)
        self.assertIn("the text", out)

    def test_inbox_failure_falls_back_to_log(self):
        with mock.patch.object(sbmsg, "deliver_system", side_effect=sbmsg.MsgError("broken")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                where, out = self.run_deliver(NO_MAIL, self.me)
        self.assertEqual(where, "log")
        self.assertIn("the text", out)

    def test_configured_email_is_used(self):
        with mock.patch.object(health.sbmail, "configured", return_value=True), \
                mock.patch.object(health.sbmail, "send") as send:
            where, _ = self.run_deliver(NO_MAIL, self.me)
        self.assertEqual(where, "email")
        send.assert_called_once()
        self.assertEqual(self.inbox(), [])

    def test_emergency_also_reaches_telegram_inbox_when_mail_works(self):
        with mock.patch.object(health.sbmail, "configured", return_value=True), mock.patch.object(health.sbmail, "send") as send:
            where, _ = self.run_deliver(NO_MAIL, self.me, kind="emergency", level="high")
        self.assertEqual(where, "email")
        self.assertTrue(send.call_args.kwargs["retry"])
        self.assertEqual(len(self.inbox()), 1)
        self.assertNotIn("because", self.inbox()[0]["brief"]["context"])

    def test_smtp_error_still_reaches_owner(self):
        with mock.patch.object(health.sbmail, "configured", return_value=True), \
                mock.patch.object(health.sbmail, "send", side_effect=OSError("connection refused")):
            where, _ = self.run_deliver(NO_MAIL, self.me)
        self.assertEqual(where, "inbox")
        self.assertIn("email failed", self.inbox()[0]["brief"]["context"])

    def test_same_report_twice_in_an_hour_bumps(self):
        self.run_deliver(NO_MAIL, self.me)
        self.run_deliver(NO_MAIL, self.me)
        msgs = self.inbox()
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["count"], 2)

    def test_long_report_is_cut_to_fit(self):
        out = io.StringIO()
        with mock.patch.object(health.sb, "owner_account", return_value=self.me), contextlib.redirect_stdout(out):
            where = health.deliver(NO_MAIL, "weekly health: all good", "x" * 20000)
        self.assertEqual(where, "inbox")
        body = self.inbox()[0]["brief"]["report"]
        self.assertTrue(body.startswith("x" * 100))
        self.assertLessEqual(len(body), sbmsg.TEXT_MAX)
        self.assertIn("x" * 20000, out.getvalue())

    def test_report_send_exits_zero_without_email(self):
        """When mail and the owner are missing, --send must leave the report in the log."""
        a = mock.Mock(send=True)
        audit = mock.Mock()
        audit.run_all.return_value = []
        audit.save.return_value = ([], [])
        with mock.patch.object(health.sbaudit, "Audit", return_value=audit), \
                mock.patch.object(health, "gather", return_value={}), \
                mock.patch.object(health, "build_report", return_value=("🟢 weekly health: all good", "Disk OK", "<p>")), \
                mock.patch.object(health, "problems", return_value=[]), \
                mock.patch.object(health.sb, "owner_account", return_value=None), \
                contextlib.redirect_stdout(io.StringIO()) as log:
            health.cmd_report(NO_MAIL, a)
        self.assertIn("written to the log only", log.getvalue())
        self.assertIn("Disk OK", log.getvalue())


class AlertKeys(unittest.TestCase):
    def test_alerts_whose_number_moves_are_remembered_by_what_they_are(self):
        self.assertEqual(health.alert_key("disk almost full: 4% free"), health.alert_key("disk almost full: 3% free"))
        self.assertEqual(health.alert_key("Cloudflare usage: 41 seats in use"),
                         health.alert_key("Cloudflare usage: 42 seats in use"))
        a, b = "the box restarted by itself at 03:10: x", "the box restarted by itself at 05:10: x"
        self.assertNotEqual(health.alert_key(a), health.alert_key(b))   # two restarts are two alerts

        with mock.patch.object(os.path, "getmtime", return_value=0):
            self.assertEqual(health.sampling_problems(30 * 60), [])
            first, = health.sampling_problems(31 * 60)
            later, = health.sampling_problems(91 * 60)
            self.assertEqual(health.alert_key(first[1]), health.alert_key(later[1]))

    def test_health_report_keeps_last_known_unknown_and_zero_distinct(self):
        usage = {"users": {"ada": {"disk": 2 << 30, "disk_stale": True}, "ben": {"disk": None},
                           "cam": {"disk": 0}, "dan": {"disk": 1 << 30}}}
        with mock.patch.object(health.sb, "read_json", return_value=usage):
            self.assertEqual(health.account_disk_readings(), {
                "ada": "2.0G (last known)", "ben": "unknown", "cam": "0B", "dan": "1.0G"})


if __name__ == "__main__":
    unittest.main()
