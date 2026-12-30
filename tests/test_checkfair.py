"""The admission policy sees the entire machine and no project identities."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
import sbcheckfair as fair  # noqa: E402
from sbcheckq import Queue  # noqa: E402


class Fair(unittest.TestCase):
    def test_one_budget_across_projects_and_pending_starts(self):
        queue = Queue(6, mode="on")
        for pid in range(6):
            queue.add(pid, 1, "check", 0)
        for pid in range(6, 18):
            queue.add(pid, 1, f"project-{pid}", 1)
        for uid in (2, 3, 4):
            queue.add(20 + uid, uid, "check", 2)
        # One pass admits all three. No worker has even had time to start yet.
        for pid in range(3):
            del queue.running[pid]
        self.assertEqual(queue.admit(3), [22, 23, 24])
        self.assertEqual(queue.used(3), 6)
        self.assertEqual(queue.admit(3), [])
        self.assertEqual(queue.add(22, 2, "exec", 3), "run")
        self.assertEqual(queue.used(3), 6)

    def test_boost_is_one_tie_break_per_account_and_expires(self):
        queue = Queue(1, mode="on")
        queue.add(1, 1, "check", 0)
        queue.add(2, 2, "batch", 1)
        for pid in (3, 4, 5):
            queue.add(pid, 3, "terminal", 2, interactive=True)
        self.assertEqual(queue.gone(1, 3), [3])
        self.assertEqual(queue.gone(3, 4), [2])
        queue.add(6, 2, "batch", 5)
        queue.add(7, 2, "terminal", 6, interactive=True)
        self.assertEqual(queue.gone(2, 7), [7])
        self.assertEqual(queue.gone(7, 33), [4])

    def test_weight_beats_a_foreground_tie_break(self):
        queue = Queue(4, mode="on")
        queue.add(1, 1, "build", 0, 2)
        queue.add(2, 2, "check", 0)
        queue.add(3, 3, "check", 0)
        queue.add(4, 1, "check", 1, interactive=True)
        queue.add(5, 2, "check", 2)
        self.assertEqual(queue.gone(3, 3), [5])

    def test_plan_never_changes_the_account_or_width(self):
        def order(frees):
            queue = Queue(4, mode="on")
            for pid in range(4):
                queue.add(pid, 9, "check", 0)
            for uid in (1, 2, 3, 4):
                queue.add(uid + 10, uid, "check", 1)
            queue.add(15, 1, "interface", 2, frees=frees)
            queue.add(16, 1, "build", 2, 2, frees=500, priority="urgent")
            queue.running.clear()
            started = queue.admit(3)
            return started, [queue.running[p]["uid"] for p in started]

        plain, ranked = order(0), order(500)
        self.assertEqual(plain[0], [11, 12, 13, 14])
        self.assertEqual(ranked[0], [15, 12, 13, 14])
        self.assertEqual(plain[1], ranked[1])

    def test_trading_places_consumes_the_earlier_turn(self):
        queue = Queue(1, mode="on")
        queue.add(0, 9, "check", 0)
        queue.add(1, 1, "cosmetic", 1)
        for uid in (2, 3, 4):
            queue.add(uid, uid, "independent", 2)
        queue.add(5, 1, "interface", 3, frees=500)
        order = []
        running = 0
        for now in range(4, 9):
            running, = queue.gone(running, now)
            order.append(running)
        self.assertEqual(order, [5, 2, 3, 4, 1])

    def test_dependencies_then_priority_then_age(self):
        rows = [{"id": i, "state": state, "waits_for": needs} for i, state, needs in (
            (1, "blocked", [9, 9]), (1, "blocked", [9]), (2, "blocked", [9, 8]), (3, "done", [9]))]
        self.assertEqual(fair.ready_dependents(rows, 9), 1)
        for value in ("-1", None, True, {}, "x", 0):
            self.assertEqual(fair.frees_count(value), 0)
        self.assertEqual(fair.frees_count("9" * 6000), fair.MAX_FREES)
        queue = Queue(1, mode="on")
        queue.add(1, 1, "check", 0)
        queue.add(2, 1, "check", 1, priority="urgent")
        queue.add(3, 1, "check", 2, frees=1)
        queue.add(4, 1, "check", 3, frees=1, priority="high")
        queue.add(5, 1, "check", 4, frees=1, priority="high")
        self.assertEqual(queue.gone(1, 5), [4])
        self.assertEqual(queue.gone(4, 6), [5])
        self.assertEqual(queue.gone(5, 7), [3])
        self.assertEqual(queue.gone(3, 8), [2])

    def test_bound_skips_under_continuous_arrivals(self):
        queue = Queue(1, mode="on")
        queue.add(0, 1, "check", 0)
        queue.add(1, 1, "independent", 0)
        running = 0
        for n in range(1, fair.MAX_SKIPS + 2):
            queue.add(n + 1, 1, "interface", n, frees=400)
            running, = queue.gone(running, n)
        self.assertEqual(running, 1)

    def test_age_turn_is_per_account_and_expires_from_grant(self):
        queue = Queue(3, mode="on")
        for pid in range(6):
            queue.add(pid, 1, "batch", 0)
        queue.add(6, 2, "batch", 1)
        self.assertEqual(queue.gone(0, 130), [3])
        self.assertEqual(queue.gone(1, 130), [6])  # next oldest eligible account
        queue.add(7, 3, "terminal", 240, interactive=True)
        self.assertEqual(queue.gone(2, 249), [7])
        queue.add(8, 4, "terminal", 250, interactive=True)
        self.assertEqual(queue.gone(3, 250), [4])

    def test_age_for_a_wide_job_is_spent_only_when_it_fits(self):
        queue = Queue(4, mode="on")
        for pid in range(4):
            queue.add(pid, 1, "batch", 0)
        queue.add(4, 1, "wide", 1, 2)
        queue.add(5, 1, "batch", 2)
        queue.add(6, 2, "terminal", 120, interactive=True)
        self.assertEqual(queue.gone(0, 121), [])
        self.assertEqual(queue.admit(122), [])
        self.assertEqual(queue.gone(1, 125), [4])
        self.assertEqual(queue.gone(2, 126), [6])

    def test_wide_head_holds_room_and_ages_across_accounts(self):
        queue = Queue(4, mode="on")
        for pid in range(4):
            queue.add(pid, 1, "check", 0)
        queue.add(4, 1, "build", 1, 2)
        queue.add(5, 1, "check", 2, frees=8)
        self.assertEqual(queue.gone(0, 3), [])
        for n in range(4, 130):
            queue.add(10 + n, n, "terminal", n, interactive=True)
        self.assertEqual(queue.admit(130), [])
        self.assertEqual(queue.gone(1, 131), [4])

    def test_grace_expires_without_an_arrival(self):
        queue = Queue(2, mode="on", headroom=True)
        queue.add(1, 1, "batch", 0)
        queue.add(2, 2, "terminal", 9, interactive=True)
        queue.gone(2, 10)
        queue.gone(1, 10)
        self.assertEqual(queue.add(3, 1, "batch", 10), "run")
        self.assertEqual(queue.add(4, 1, "batch", 10), "wait")
        self.assertEqual(queue.admit(10.9), [])
        self.assertEqual(queue.admit(11), [4])
        queue.gone(4, 20)
        self.assertEqual(queue.add(5, 1, "batch", 20), "run")

    def test_report_uses_original_order_and_off_never_compares(self):
        for mode in ("report", "off", "unknown"):
            changes = []
            queue = Queue(1, mode=mode, difference=lambda reason, *_: changes.append(reason))
            queue.add(1, 1, "check", 0)
            queue.add(2, 1, "check", 1)
            queue.add(3, 2, "terminal", 2, interactive=True)
            self.assertEqual(queue.gone(1, 3), [2])
            self.assertEqual(changes, [] if mode == "off" else ["foreground"])
            self.assertEqual(queue.comparison["different"], len(changes))
