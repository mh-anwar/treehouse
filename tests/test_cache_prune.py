"""Cache pruning: old entries of nested caches (one Playwright build at a time) go, ones in use stay.
    python3 -m unittest discover -s tests -v"""

import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbclean  # noqa: E402

DAY = 86400


class NestedCaches(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="sbcache-")
        pw = os.path.join(self.home, ".cache", "ms-playwright")
        for name, age in (("chromium-1248", 30), ("chromium-1254", 1)):
            d = os.path.join(pw, name)
            os.makedirs(d)
            f = os.path.join(d, "chrome")
            open(f, "w").write("x" * 1000)
            t = time.time() - age * DAY
            os.utime(f, (t, t))
            os.utime(d, (t, t))
        t = time.time() - DAY  # the folder itself was touched recently (the new build went in)
        os.utime(pw, (t, t))

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def test_old_build_goes_new_one_stays(self):
        plan = {"cache_ttl_days": 7, "tmp_ttl_days": 3, "tmp_dirs": []}
        rows = sbclean.clean_caches(plan, self.home, time.time(), set(), False, False)
        gone = {os.path.basename(r["path"]) for r in rows}
        self.assertIn("chromium-1248", gone)
        self.assertNotIn("chromium-1254", gone)
        self.assertNotIn("ms-playwright", gone)
        self.assertTrue(os.path.isdir(os.path.join(self.home, ".cache", "ms-playwright", "chromium-1254")))

    def test_nested_claude_tmp_prunes_only_stale_projects(self):
        tmp = tempfile.mkdtemp(prefix="sbtmp-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        cdir = os.path.join(tmp, f"claude-{os.getuid()}")
        for name, age in (("-old-proj", 5), ("-active-proj", 0)):
            d = os.path.join(cdir, name)
            os.makedirs(d)
            f = os.path.join(d, "blob")
            open(f, "w").write("x" * 1000)
            t = time.time() - age * DAY
            os.utime(f, (t, t))
            os.utime(d, (t, t))
        os.utime(cdir, (time.time(), time.time()))
        plan = {"cache_ttl_days": 7, "tmp_ttl_days": 2, "tmp_dirs": [tmp]}
        rows = sbclean.clean_caches(plan, self.home, time.time(), set(), False, False)
        gone = {os.path.basename(r["path"]) for r in rows}
        self.assertIn("-old-proj", gone)
        self.assertNotIn("-active-proj", gone)
        self.assertTrue(os.path.isdir(os.path.join(cdir, "-active-proj")))


if __name__ == "__main__":
    unittest.main()
