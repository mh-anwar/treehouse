"""The janitor's "fully backed up" check (sbclean.backed_up) and which projects it finds (sbclean.find_projects).
    python3 tests/test_backed_up.py"""

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbclean  # noqa: E402

ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t",
           GIT_COMMITTER_EMAIL="t@example.com", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, env=ENV, check=True, capture_output=True)


class BackedUp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sbbackup-")
        self.remote = os.path.join(self.tmp, "remote.git")
        git(self.tmp, "init", "-q", "--bare", "-b", "main", self.remote)
        self.repo = os.path.join(self.tmp, "home", "app")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q", "-b", "main")
        with open(os.path.join(self.repo, "a.txt"), "w") as f:
            f.write("a\n")
        git(self.repo, "add", "a.txt")
        git(self.repo, "commit", "-q", "-m", "a")
        git(self.repo, "remote", "add", "origin", self.remote)
        git(self.repo, "push", "-q", "origin", "main")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _ignore(self, *pats):
        with open(os.path.join(self.repo, ".gitignore"), "w") as f:
            f.write("\n".join(pats) + "\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-q", "-m", "ignore")
        git(self.repo, "push", "-q", "origin", "main")

    def test_ignored_secret_not_backed_up(self):
        self._ignore(".env", "node_modules/")
        open(os.path.join(self.repo, ".env"), "w").close()
        self.assertFalse(sbclean.backed_up(self.repo))

    def test_ignored_build_output_is_fine(self):
        self._ignore("node_modules/", "dist/", "*.log")
        for d in ("node_modules/x", "dist"):
            os.makedirs(os.path.join(self.repo, d))
            open(os.path.join(self.repo, d, "f.js"), "w").close()
        open(os.path.join(self.repo, "debug.log"), "w").close()
        self.assertTrue(sbclean.backed_up(self.repo))

    def test_detached_head_commit(self):
        git(self.repo, "checkout", "-q", "--detach")
        with open(os.path.join(self.repo, "a.txt"), "a") as f:
            f.write("loose\n")
        git(self.repo, "commit", "-q", "-am", "loose")
        self.assertFalse(sbclean.backed_up(self.repo))

    def test_clean_and_pushed(self):
        self.assertTrue(sbclean.backed_up(self.repo))

    def test_dirty(self):
        with open(os.path.join(self.repo, "a.txt"), "a") as f:
            f.write("more\n")
        self.assertFalse(sbclean.backed_up(self.repo))

    def test_untracked(self):
        open(os.path.join(self.repo, "new.txt"), "w").close()
        self.assertFalse(sbclean.backed_up(self.repo))

    def test_unpushed_commit(self):
        with open(os.path.join(self.repo, "a.txt"), "a") as f:
            f.write("more\n")
        git(self.repo, "commit", "-q", "-am", "b")
        self.assertFalse(sbclean.backed_up(self.repo))

    def test_unpushed_branch(self):
        git(self.repo, "checkout", "-q", "-b", "side")
        with open(os.path.join(self.repo, "b.txt"), "w") as f:
            f.write("b\n")
        git(self.repo, "add", "b.txt")
        git(self.repo, "commit", "-q", "-m", "b")
        git(self.repo, "checkout", "-q", "main")
        self.assertFalse(sbclean.backed_up(self.repo))

    def test_stash(self):
        with open(os.path.join(self.repo, "a.txt"), "a") as f:
            f.write("more\n")
        git(self.repo, "stash", "-q")
        self.assertFalse(sbclean.backed_up(self.repo))

    def test_no_remote(self):
        git(self.repo, "remote", "remove", "origin")
        self.assertFalse(sbclean.backed_up(self.repo))

    def test_not_git(self):
        d = os.path.join(self.tmp, "home", "notes")
        os.makedirs(d)
        self.assertFalse(sbclean.backed_up(d))

    def test_find_projects(self):
        home = os.path.join(self.tmp, "home")
        for d in ("notes", ".hidden", "keep", "services"):
            os.makedirs(os.path.join(home, d), exist_ok=True)
        for d in ("keep", "services", ".hidden"):
            git(os.path.join(home, d), "init", "-q")
        legacy = os.path.join(home, "projects", "old")
        os.makedirs(legacy)
        git(legacy, "init", "-q")
        found = sbclean.find_projects(home)
        self.assertEqual([n for n, _ in found], ["app", "old"])


    def test_pass_archives_pushed_but_never_touches_unpushed_work(self):
        """The whole janitor pass, over the disk budget with deletion on: an old pushed project is archived (moved,
        restorable), an equally old project with an unpushed commit stays exactly where it is."""
        home = os.path.join(self.tmp, "home")
        wip = os.path.join(home, "wip")
        os.makedirs(wip)
        git(wip, "init", "-q", "-b", "main")
        with open(os.path.join(wip, "work.txt"), "w") as f:
            f.write("only copy\n")
        git(wip, "add", "work.txt")
        git(wip, "commit", "-q", "-m", "w")
        git(wip, "remote", "add", "origin", self.remote)  # has a remote, but this commit was never pushed
        old = time.time() - 60 * 86400
        for top in (self.repo, wip):
            for d, dirs, files in os.walk(top):
                for n in dirs + files:
                    os.utime(os.path.join(d, n), (old, old), follow_symlinks=False)
            os.utime(top, (old, old))
        plan = {"project_ttl_days": 20, "warn_days": 3, "cache_ttl_days": 30, "tmp_ttl_days": 3, "tmp_dirs": [],
                "archive_days": 14}
        saved = os.environ.get("HOME")
        os.environ["HOME"] = home
        try:
            res = sbclean.run_pass(plan)
            self.assertEqual([a["name"] for a in res["archived"]], ["app"])
            self.assertTrue(os.path.isdir(os.path.join(res["archived"][0]["path"], "app", ".git")))
            self.assertFalse(os.path.exists(self.repo))
            # far over the disk budget with deletion on: archives may go, unpushed work still may not
            res = sbclean.run_pass(dict(plan, usage=10**12, budget=1, over_budget_delete=True))
        finally:
            os.environ["HOME"] = saved
        with open(os.path.join(wip, "work.txt")) as f:
            self.assertEqual(f.read(), "only copy\n")
        self.assertFalse(any(d["path"].startswith(wip) for d in res["deleted"]), res["deleted"])

    def test_unpushed_submodule_commit(self):
        lib = os.path.join(self.tmp, "lib.git")
        git(self.tmp, "clone", "-q", "--bare", self.remote, lib)
        git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", lib, "lib")
        sub = os.path.join(self.repo, "lib")
        with open(os.path.join(sub, "x.txt"), "w") as f:
            f.write("x\n")
        git(sub, "add", "x.txt")
        git(sub, "commit", "-q", "-m", "x")
        git(self.repo, "add", "lib")
        git(self.repo, "commit", "-q", "-m", "lib")
        git(self.repo, "push", "-q", "origin", "main")
        self.assertFalse(sbclean.backed_up(self.repo))   # the submodule's commit was never pushed
        git(sub, "push", "-q", "origin", "HEAD:main")
        git(sub, "fetch", "-q", "origin")
        self.assertTrue(sbclean.backed_up(self.repo))

    def test_over_budget_keeps_what_this_pass_archived(self):
        """Archives live in the same home, so archiving frees nothing; over the budget, older archives go, but one
        made in this very pass stays so its owner still has time to restore it."""
        home = os.path.join(self.tmp, "home")
        old = time.time() - 60 * 86400
        for d, dirs, files in os.walk(self.repo):
            for n in dirs + files:
                os.utime(os.path.join(d, n), (old, old), follow_symlinks=False)
        os.utime(self.repo, (old, old))
        prev = os.path.join(sbclean.archive_root(home), "prev-2026-01-01")
        os.makedirs(os.path.join(prev, "prev"))
        with open(os.path.join(prev, sbclean.ARCHIVE_META), "w") as f:
            f.write('{"name": "prev", "archived_at": %d}' % (time.time() - 2 * 86400))
        plan = {"project_ttl_days": 20, "warn_days": 3, "cache_ttl_days": 30, "tmp_ttl_days": 3, "tmp_dirs": [],
                "archive_days": 14, "usage": 10**12, "budget": 1, "over_budget_delete": True}
        saved = os.environ.get("HOME")
        os.environ["HOME"] = home
        try:
            res = sbclean.run_pass(plan)
        finally:
            os.environ["HOME"] = saved
        self.assertEqual([a["name"] for a in res["archived"]], ["app"])
        self.assertTrue(os.path.isdir(os.path.join(res["archived"][0]["path"], "app", ".git")))
        self.assertFalse(os.path.exists(prev))
        self.assertEqual([a["name"] for a in res["archives"]], ["app"])

if __name__ == "__main__":
    unittest.main()
