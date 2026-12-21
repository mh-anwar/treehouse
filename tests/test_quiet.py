"""NOTIFY=quiet: routine messages to the owner wait for one daily digest; emergencies and decisions go out now."""
import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import sbcommon as sb  # noqa: E402


def load_health():
    path = os.path.join(HERE, "..", "lib", "sharedbox-health")
    loader = importlib.machinery.SourceFileLoader("sbhealth_quiet", path)
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(m)
    return m


class Quiet(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self._digest = sb.DIGEST
        sb.DIGEST = os.path.join(self.d, "digest.jsonl")

    def tearDown(self):
        sb.DIGEST = self._digest

    def test_all_sends_everything(self):
        self.assertTrue(sb.notify_now({"NOTIFY": "all"}, "treehouse services failed: x"))
        self.assertFalse(os.path.exists(sb.DIGEST))

    def test_quiet_keeps_routine_for_the_digest(self):
        cfg = {"NOTIFY": "quiet"}
        self.assertFalse(sb.notify_now(cfg, "the box restarted by itself at 04:00: watchdog"))
        self.assertFalse(sb.notify_now(cfg, "requests: installed 2 requested package(s)"))
        self.assertTrue(sb.notify_now(cfg, "disk almost full: 3% free"))
        self.assertTrue(sb.notify_now(cfg, "disk sda SMART health: FAILED"))
        self.assertTrue(sb.notify_now(cfg, "anything", kind="decision"))
        items = sb.take_digest()
        self.assertEqual([i["subject"][:11] for i in items], ["the box res", "requests: i"])
        self.assertEqual(sb.take_digest(), [])

    def test_daily_digest_once_at_its_hour(self):
        h = load_health()
        h.DIGEST_STATE = os.path.join(self.d, "digest.json")
        sent = []
        h.deliver = lambda cfg, subject, text, **kw: sent.append((subject, text, kw))
        cfg = {"NOTIFY": "quiet", "DIGEST_TIME": "09"}
        sb.notify_now(cfg, "treehouse services failed: a")
        sb.notify_now(cfg, "treehouse services failed: a")   # the same thing twice: one line
        nine = time.mktime((2026, 12, 21, 9, 5, 0, 0, 0, -1))
        self.assertFalse(h.send_digest(cfg, now=nine - 3600))   # not its hour
        self.assertTrue(h.send_digest(cfg, now=nine))
        self.assertEqual(len(sent), 1)
        self.assertIn("1 thing", sent[0][0])
        self.assertEqual(sent[0][1].count("treehouse services failed: a"), 1)
        self.assertFalse(h.send_digest(cfg, now=nine + 600))    # once a day
        sb.notify_now(cfg, "metrics sampling stopped 40 min ago")
        self.assertFalse(h.send_digest(cfg, now=nine + 86400 - 7200))
        self.assertTrue(h.send_digest(cfg, now=nine + 86400))
        # nothing happened: nothing sent
        self.assertFalse(h.send_digest(cfg, now=nine + 2 * 86400))
        self.assertEqual(len(sent), 2)


if __name__ == "__main__":
    unittest.main()
