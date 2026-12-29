"""The dashboard can be down even on a machine that still answers SSH."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import sbuptime as up  # noqa: E402


class Availability(unittest.TestCase):
    def test_partition_and_blind_observer(self):
        rows = [{"ts": 1}]
        for t in (60, 120, 180, 600, 660):
            probes = up.sample({"oakbox": "100.64.0.1", "birchbox": "100.64.0.2"}, 8090,
                               lambda ip, port: ip.endswith(".1") or t in (60, 660))
            rows.append({"ts": t, "dashboards": probes})
        stats = up.summary(rows + rows[::-1], 0, 720)
        self.assertEqual(stats["birchbox"], dict(answered_pct=33.333, down_s=240, longest_down_s=180,
                                                unknown_s=360, last=660, ok=True))
        self.assertEqual(stats["oakbox"]["answered_pct"], 100)
        self.assertEqual(stats["oakbox"]["unknown_s"], 360)
        self.assertIn("unobserved", next(up.lines(stats)))

    def test_rolling_upgrade_and_clock_steps(self):
        self.assertFalse(up.summary([{"ts": 10}, {"ts": 300, "dashboards": {"local": True}}], 0, 100))
        self.assertIsNone(up.summary([{"ts": 10, "dashboards": {"local": True}}], 0, 10)["local"]["answered_pct"])
