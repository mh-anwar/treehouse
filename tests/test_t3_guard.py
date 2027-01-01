"""T3 never comes up empty where it had threads (lib/sbt3guard.py): its start, its upkeep, the alert and the backup copy.
    python3 -m unittest tests.test_t3_guard -v"""

import argparse
import contextlib
import io
import os
import shutil
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402

box = sbtestenv.load_box()
import sbbackupauto as auto  # noqa: E402
import sbboxt3 as t3  # noqa: E402
import sbboxt3tick as tick  # noqa: E402
import sbproblems  # noqa: E402
import sbt3guard as guard  # noqa: E402


def history(db, n):
    os.makedirs(os.path.dirname(db), exist_ok=True)
    with contextlib.closing(sqlite3.connect(db)) as con:
        con.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id)")
        con.executemany("INSERT INTO orchestration_v2_projection_threads VALUES (?)", [(i,) for i in range(n)])
        con.commit()


class Guard(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.db = os.path.join(self.home, guard.DB)

    def test_a_history_that_went_away_is_noticed_until_it_is_back(self):
        self.assertEqual(guard.check(self.home), "")   # a new account: nothing to lose
        history(self.db, 40)
        self.assertEqual(guard.check(self.home), "")
        away = self.home + "/elsewhere"
        os.rename(os.path.join(self.home, ".t3"), away)
        self.assertIn("40 threads", guard.check(self.home))
        history(self.db, 0)                              # the empty one T3 would make
        self.assertIn("40 threads", guard.check(self.home))
        shutil.rmtree(os.path.join(self.home, ".t3"))
        os.rename(away, os.path.join(self.home, ".t3"))
        self.assertEqual(guard.check(self.home), "")

    def test_doubt_and_a_few_deleted_threads_never_count_as_lost(self):
        history(self.db, guard.MIN_THREADS - 1)
        guard.check(self.home)
        os.unlink(self.db)
        self.assertEqual(guard.check(self.home), "")
        history(self.db, 40)
        guard.check(self.home)
        with open(self.db, "wb") as f:
            f.write(b"not a database" * 100)
        self.assertIsNone(guard.threads(self.db))
        self.assertEqual(guard.check(self.home), "")

    def test_beginning_again_on_purpose(self):
        history(self.db, 40)
        guard.check(self.home)
        os.unlink(self.db)
        guard.forget(self.home)
        self.assertEqual(guard.check(self.home), "")

    def test_only_missing_threads_keep_t3_off(self):
        with mock.patch.object(t3.sbt3guard, "check", return_value="it had 40 threads"), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as e:
            t3.cmd_t3_guard(argparse.Namespace())
        self.assertEqual(e.exception.code, t3.T3_LOST_EXIT)
        self.assertIn("40 threads", err.getvalue())
        with mock.patch.object(t3.sbt3guard, "check", side_effect=OSError("no")), contextlib.redirect_stderr(io.StringIO()):
            t3.cmd_t3_guard(argparse.Namespace())   # returns: T3 starts

    def test_the_unit_checks_before_t3_starts(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(t3, "UNIT_DIR", d), mock.patch.object(t3, "sctl"), \
                mock.patch.object(t3, "t3_ports", return_value=(20000, 20099)), mock.patch.object(t3, "is_friend", return_value=True):
            t3.t3_write_units("100.64.0.1", {"T3CODE_PORT": "20099"})
            with open(os.path.join(d, t3.T3_UNIT)) as f:
                unit = f.read()
        self.assertLess(unit.index("_t3-guard; [ $$? != 75 ]"), unit.index("ExecStart=/usr/local/bin/t3 serve"))

    def test_the_other_t3_of_the_site_is_watched_too(self):
        site = os.path.join(self.home, "other")
        history(os.path.join(site, guard.DB), 40)
        with mock.patch.object(tick, "HOME", self.home), mock.patch.object(tick, "is_t3_owner", return_value=True), \
                mock.patch.object(tick, "CFG", {"OWNER_T3_PORT": "3773", "OWNER_SITE_T3": "3775 " + site}):
            self.assertEqual(tick.t3_lost(), "")
            shutil.rmtree(site)
            self.assertIn("40 threads", tick.t3_lost())

    def test_t3_given_up_on_comes_back_but_not_one_turned_off(self):
        for enabled, back in (("enabled", True), ("disabled", False)):
            calls = []

            def sctl(*a, **_):
                calls.append(a[0])
                return types.SimpleNamespace(returncode=0, stdout=enabled if a[0] == "is-enabled" else "active")
            with mock.patch.object(t3, "sctl", sctl):
                self.assertEqual(t3.t3_revive(), back)
            self.assertEqual("start" in calls, back)

    def test_the_alert_is_urgent_and_readable(self):
        got = sbproblems.classify("T3 of ada has lost its threads: it had 40 threads", "birchbox", "ada")
        self.assertEqual(got["kind"], "t3-lost")
        self.assertIn("t3-lost", sbproblems.URGENT)
        self.assertIn("birchbox", sbproblems.plain("t3-lost", "birchbox")[1])


class Copies(unittest.TestCase):
    def test_low_space_or_empty_history_preserves_the_last_good_copy(self):
        space = self.enterContext(mock.patch.object(auto, "free_total", return_value=(80 << 30, 100 << 30)))
        with tempfile.TemporaryDirectory() as d:
            src, dst = os.path.join(d, "live", "db"), os.path.join(d, "copy", "db")
            history(src, 40)
            os.makedirs(os.path.dirname(dst))
            self.assertEqual(auto.copy_db(src, dst), 0)
            os.unlink(src)
            for threads, free in [(41, 0), (0, 80 << 30)]:
                history(src, threads)
                os.utime(src, (os.stat(dst).st_mtime + 60,) * 2)
                space.return_value = (free, 100 << 30)
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(auto.copy_db(src, dst), 1)
                self.assertEqual(guard.threads(dst), 40)
                os.unlink(src)

    def test_a_history_that_is_gone_keeps_its_copy(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("ada", "left"):
                os.mkdir(os.path.join(d, name))
            with mock.patch.object(auto, "T3_COPIES", d), \
                    mock.patch.object(auto, "t3_sources", return_value=[("ada", None, os.path.join(d, "nothing"))]):
                self.assertEqual(auto.copy_t3({}), [])
            self.assertEqual(os.listdir(d), ["ada"])   # the account that left the machine goes


if __name__ == "__main__":
    unittest.main()
