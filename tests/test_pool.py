import unittest
from datetime import datetime, timedelta, timezone

import sbtestenv  # noqa: F401
import sbpool


class PoolTest(unittest.TestCase):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def row(self, **kw):
        return sbpool.capacity(self.now, **dict(dict(units=1, week=0.23, short=1,
                               week_reset=None, short_reset=None), **kw))

    def test_refusal_beats_estimate_then_expires(self):
        later = self.now + timedelta(minutes=25)
        blocked = self.row(refused=True, retry=later)
        self.assertTrue(blocked["unavailable"])
        self.assertEqual(blocked["retry_at"], later.isoformat())
        self.assertFalse(self.row(refused=True, retry=self.now)["unavailable"])
        self.assertTrue(self.row(exhausted=True)["unavailable"])

    def test_longest_exhausted_window_wins(self):
        later = self.now + timedelta(days=2)
        row = self.row(week=0, short=0, week_reset=later, short_reset=self.now + timedelta(hours=1))
        self.assertEqual(row["retry_at"], later.isoformat())
        self.assertEqual(list(sbpool.weights([row])), [(1, 1)])

    def test_dont_fill_one_account_or_drain_reserve(self):
        rows = [self.row(week=1, units=20), self.row(), self.row(short=0.03), self.row(week=0.02)]
        fast, other, low, lower = sbpool.weights(rows)
        self.assertEqual((fast, other), ((100, 800), (100, 200)))
        self.assertEqual(low[0], 40)
        self.assertEqual(lower[0], 40)
        self.assertLess(self.row(short=0.15)["score"], self.row(short=0.3)["score"])

    def test_missing_probe_is_a_reserve(self):
        self.assertEqual(self.row(failing=True)["tier"], 1)
        self.assertEqual(list(sbpool.weights([])), [])
