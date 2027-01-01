"""Cache pruning: old entries of nested caches (one Playwright build at a time) go, ones in use stay.
    python3 -m unittest discover -s tests -v"""

import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbclean  # noqa: E402

DAY = 86400


class CacheRetention(unittest.TestCase):
    def test_over_budget_no_blanket_purge_or_tmp_checkout_deletion(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        temp = Path(home, "temp")
        repo = temp / "checkout"
        (repo / ".git").mkdir(parents=True)
        tool = Path(home, ".cache", "unknown")
        tool.parent.mkdir()
        tool.write_text("new")
        pip = tool.parent / "pip"
        pip.mkdir()
        (pip / "wheel").write_text("cached")
        plan = dict(cache_ttl_days=30, tmp_ttl_days=2, tmp_dirs=[str(temp)], usage=2, budget=1,
                    project_ttl_days=20, warn_days=3, archive_days=14)
        with mock.patch.dict(os.environ, HOME=home), mock.patch.object(sbclean, "_tool_running", return_value=False):
            self.assertFalse(sbclean.run_pass(plan)["deleted"])
            with mock.patch.object(time, "time", return_value=time.time() + 3 * DAY):
                self.assertEqual([r["path"] for r in sbclean.run_pass(plan)["deleted"]], [str(pip)])
        self.assertTrue(tool.exists() and repo.exists())


    def test_pressure_uses_native_prunes_and_keeps_busy_stores(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        uv, pnpm = Path(home, ".cache/uv"), Path(home, ".local/share/pnpm/store")
        for store in (uv, pnpm):
            store.mkdir(parents=True)
        plan = dict(cache_ttl_days=30, tmp_ttl_days=2, tmp_dirs=[], disk_pressure=True)
        with mock.patch.object(sbclean, "_tool", side_effect=lambda _, name: (name, "")), \
                mock.patch.object(sbclean, "_tool_running", return_value=False), \
                mock.patch.object(sbclean, "my_paths", return_value=set()), mock.patch.object(sbclean.subprocess, "run") as run:
            sbclean.clean_caches(plan, home, time.time(), set(), True)
            run.assert_not_called()
            sbclean.clean_caches(plan, home, time.time(), {str(uv)}, False)
            self.assertEqual([c.args[0] for c in run.call_args_list], [["pnpm", "store", "prune"]])
            run.reset_mock()
            sbclean.clean_caches(plan, home, time.time(), set(), False)
            self.assertCountEqual([c.args[0] for c in run.call_args_list], [["pnpm", "store", "prune"], ["uv", "cache", "prune"]])


class NestedCaches(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="sbcache-")
        pw = os.path.join(self.home, ".cache", "ms-playwright")
        for name, age in (("chromium-1248", 30), ("chromium-1254", 1)):
            d = os.path.join(pw, name)
            os.makedirs(d)
            f = os.path.join(d, "chrome")
            Path(f).write_text("x" * 1000)
            t = time.time() - age * DAY
            os.utime(f, (t, t))
            os.utime(d, (t, t))
        t = time.time() - DAY  # the folder itself was touched recently (the new build went in)
        os.utime(pw, (t, t))

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def test_old_build_goes_new_one_stays(self):
        plan = {"cache_ttl_days": 7, "tmp_ttl_days": 3, "tmp_dirs": []}
        rows = sbclean.clean_caches(plan, self.home, time.time(), set(), False)
        gone = {os.path.basename(r["path"]) for r in rows}
        self.assertIn("chromium-1248", gone)
        self.assertNotIn("chromium-1254", gone)
        self.assertNotIn("ms-playwright", gone)
        self.assertTrue(os.path.isdir(os.path.join(self.home, ".cache", "ms-playwright", "chromium-1254")))

    def test_fresh_build_needs_no_walk_and_stale_size_uses_one_walk(self):
        root = Path(self.home, ".cache", "ms-playwright")
        stale, fresh = root / "chromium-1248", root / "chromium-1254"
        now = time.time()
        old = now - 30 * DAY
        nested = stale / "nested"
        nested.mkdir()
        (nested / "data").write_bytes(b"test")
        for path in (stale, nested, nested / "data"):
            os.utime(path, (old, old))
        size = sbclean.tree_size(stale)
        plan = {"cache_ttl_days": 7, "tmp_ttl_days": 3, "tmp_dirs": [], "disk_pressure": True}
        with mock.patch.object(os, "scandir", wraps=os.scandir) as scans:
            rows = sbclean.clean_caches(plan, self.home, now, set(), True)
        self.assertEqual(rows, [{"path": str(stale), "bytes": size, "reason": "cache"}])
        visits = [call.args[0] for call in scans.call_args_list]
        self.assertNotIn(str(fresh), visits)
        self.assertEqual(visits.count(str(stale)), 1)
        self.assertEqual(visits.count(str(nested)), 1)

    def test_recent_reads_git_and_incomplete_walks_keep_old_folders(self):
        root = Path(self.home, ".cache")
        now = time.time()
        old = now - 30 * DAY
        for name in ("recent", "repo", "busy", "unreadable"):
            (root / name).mkdir()
        note = root / "recent" / "note"
        note.touch()
        os.utime(note, (now, old))
        (root / "repo" / ".git").mkdir()
        os.utime(root / "repo" / ".git", (old, old))
        for name in ("recent", "repo", "busy", "unreadable"):
            os.utime(root / name, (old, old))
        self.assertEqual(sbclean.last_used(str(root / "recent")), note.stat().st_atime)
        scan = os.scandir

        def restricted(path):
            if path == str(root / "unreadable"):
                raise PermissionError
            return scan(path)

        plan = {"cache_ttl_days": 7, "tmp_ttl_days": 3, "tmp_dirs": []}
        with mock.patch.object(os, "scandir", side_effect=restricted):
            rows = sbclean.clean_caches(plan, self.home, now, {str(root / "busy")}, True)
        self.assertEqual([row["path"] for row in rows], [str(root / "ms-playwright" / "chromium-1248")])

    def test_nested_claude_tmp_prunes_only_stale_projects(self):
        tmp = tempfile.mkdtemp(prefix="sbtmp-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        cdir = os.path.join(tmp, f"claude-{os.getuid()}")
        for name, age in (("-old-proj", 5), ("-active-proj", 0)):
            d = os.path.join(cdir, name)
            os.makedirs(d)
            f = os.path.join(d, "blob")
            Path(f).write_text("x" * 1000)
            t = time.time() - age * DAY
            os.utime(f, (t, t))
            os.utime(d, (t, t))
        os.utime(cdir, (time.time(), time.time()))
        plan = {"cache_ttl_days": 7, "tmp_ttl_days": 2, "tmp_dirs": [tmp]}
        rows = sbclean.clean_caches(plan, self.home, time.time(), set(), False)
        gone = {os.path.basename(r["path"]) for r in rows}
        self.assertIn("-old-proj", gone)
        self.assertNotIn("-active-proj", gone)
        self.assertTrue(os.path.isdir(os.path.join(cdir, "-active-proj")))


if __name__ == "__main__":
    unittest.main()


class AgentScratch(unittest.TestCase):
    """/tmp/claude-<uid>/<project>/<session>/ (tmpfs = RAM): a session nothing changed in for hours goes."""

    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="sbscratch-")
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.root = os.path.join(self.base, f"claude-{os.getuid()}")
        self.now = time.time() + 5 * 3600  # everything made below is 5 hours old by then (change time included)
        self.pnpm_running = False
        saved = sbclean._pnpm_running
        sbclean._pnpm_running = lambda: self.pnpm_running
        self.addCleanup(setattr, sbclean, "_pnpm_running", saved)

    def make(self, rel, body="x" * 100):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(body)
        return p

    def test_stale_sessions_go_fresh_ones_stay(self):
        self.make("-home-ada-proj/old-session/scratchpad/notes.txt")
        ro = os.path.dirname(self.make("-home-ada-proj/old-session/pkg/node/lib/index.js"))
        os.chmod(ro, 0o555)  # unpacked trees come read-only
        os.chmod(os.path.dirname(ro), 0o555)
        fresh = self.make("-home-ada-proj/busy-session/scratchpad/deep/out.log")
        os.utime(fresh, (self.now - 3600, self.now - 3600))  # written an hour ago, deep inside
        self.make("loose.sh")
        self.make("-home-ada-gone/s1/x.txt")
        pnpm = os.path.join(self.base, ".pnpm-store")
        os.makedirs(os.path.join(pnpm, "v10"))
        self.pnpm_running = True
        rows = sbclean.clean_scratch({"hours": 4}, self.now, self.base, pnpm)
        self.assertEqual(sorted(os.path.relpath(r["path"], self.root) for r in rows),
                         ["-home-ada-gone/s1", "-home-ada-proj/old-session", "loose.sh"])
        self.assertFalse(any(r.get("error") for r in rows))
        self.assertTrue(os.path.exists(fresh))
        self.assertTrue(os.path.isdir(pnpm))  # 5 hours old, and pnpm runs
        self.pnpm_running = False
        later = self.now + 8 * 3600
        rows = sbclean.clean_scratch({"hours": 4}, later, self.base, pnpm)
        gone = {os.path.relpath(r["path"], self.base) for r in rows}
        self.assertIn(".pnpm-store", gone)
        self.assertFalse(os.path.exists(os.path.join(self.root, "-home-ada-gone")))  # emptied project folder too
        self.assertEqual(sbclean.clean_scratch({"hours": 0}, later + 86400, self.base, pnpm), [])
