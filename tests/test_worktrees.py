"""Agents' leftover git worktrees (lib/sbclean.py clean_worktrees): one goes only when nothing in it exists anywhere
else. Real git repos and a real remote in a temp home; ages faked with utime."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbclean  # noqa: E402

OLD = time.time() - 30 * 86400


def git(cwd, *args):
    subprocess.run(["git", "-C", cwd, "-c", "user.name=ada", "-c", "user.email=ada@example.net", *args],
                   check=True, capture_output=True)


def age(path, t=OLD):
    for d, dirs, files in os.walk(path):
        for n in dirs + files:
            os.utime(os.path.join(d, n), (t, t), follow_symlinks=False)
        os.utime(d, (t, t))


class Worktrees(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home)
        remote = os.path.join(self.home, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
        self.repo = os.path.join(self.home, "app")
        subprocess.run(["git", "init", "-q", "-b", "main", self.repo], check=True)
        with open(os.path.join(self.repo, ".gitignore"), "w") as f:
            f.write("node_modules/\n.env.local\n")
        with open(os.path.join(self.repo, ".env.local"), "w") as f:
            f.write("KEY=1\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-qm", "init")
        git(self.repo, "remote", "add", "origin", remote)
        git(self.repo, "push", "-q", "origin", "main")

    def wt(self, name, base=None):
        path = os.path.join(base or os.path.join(self.repo, ".claude", "worktrees"), name)
        git(self.repo, "worktree", "add", "-q", "-b", name, path, "main")
        return path

    def run_clean(self, dry=False):
        rows = sbclean.clean_worktrees(self.home, time.time(), 7, set(), dry, report_kept=True)
        return {os.path.basename(r["path"]): ("removed" if not r.get("kept") else r["reason"]) for r in rows}

    def test_only_worktrees_with_nothing_unique_go(self):
        clean = self.wt("clean")
        os.makedirs(os.path.join(clean, "node_modules", "x"))           # build output: no loss
        unpushed = self.wt("unpushed")
        with open(os.path.join(unpushed, "a.txt"), "w") as f:
            f.write("work\n")
        git(unpushed, "add", "a.txt")
        git(unpushed, "commit", "-qm", "work only here")
        untracked = self.wt("untracked")
        with open(os.path.join(untracked, "notes.md"), "w") as f:
            f.write("draft\n")
        env_same = self.wt("env-same")
        shutil.copy(os.path.join(self.repo, ".env.local"), env_same)    # copied from the main checkout: no loss
        env_diff = self.wt("env-diff")
        with open(os.path.join(env_diff, ".env.local"), "w") as f:
            f.write("KEY=only-here\n")
        pushed = self.wt("pushed")
        with open(os.path.join(pushed, "b.txt"), "w") as f:
            f.write("done\n")
        git(pushed, "add", "b.txt")
        git(pushed, "commit", "-qm", "pushed work")
        git(pushed, "push", "-q", "origin", "pushed")
        recent = self.wt("recent")
        for p in (clean, unpushed, untracked, env_same, env_diff, pushed, recent):
            age(p)
        age(os.path.join(self.repo, ".git", "worktrees"))
        os.utime(os.path.join(self.repo, ".git", "worktrees", "recent", "index"))  # git used in it today

        dry = self.run_clean(dry=True)
        self.assertTrue(os.path.isdir(clean))                           # a dry run removes nothing
        got = self.run_clean()
        self.assertEqual(got["clean"], "removed")
        self.assertEqual(got["env-same"], "removed")
        self.assertEqual(got["pushed"], "removed")
        self.assertIn("aren't on any remote", got["unpushed"])
        self.assertIn("aren't committed", got["untracked"])
        self.assertIn(".env.local", got["env-diff"])
        self.assertIn("used 0 day(s) ago", got["recent"])
        self.assertEqual(dry, got)
        self.assertFalse(os.path.exists(clean))
        self.assertTrue(os.path.isdir(unpushed) and os.path.isdir(untracked) and os.path.isdir(env_diff))
        branches = subprocess.run(["git", "-C", self.repo, "branch"], capture_output=True, text=True).stdout
        self.assertIn("clean", branches)                                # its branch is kept
        self.assertEqual(self.run_clean()["unpushed"], got["unpushed"])  # nothing changes on a second pass

    def test_in_use_or_recent_t3_thread_keeps_it(self):
        t3 = self.wt("t3-thread", base=os.path.join(self.home, ".t3", "worktrees", "app"))
        idle = self.wt("t3-idle", base=os.path.join(self.home, ".t3", "worktrees", "app"))
        busy = self.wt("busy")
        for p in (t3, idle, busy):
            age(p)
        age(os.path.join(self.repo, ".git", "worktrees"))
        db = os.path.join(self.home, ".t3", "userdata", "statev2.sqlite")
        os.makedirs(os.path.dirname(db))
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, updated_at TEXT, "
                    "deleted_at TEXT, payload_json TEXT)")
        now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        con.execute("INSERT INTO orchestration_v2_projection_threads VALUES ('t1', ?, NULL, ?)",
                    (now, json.dumps({"worktreePath": t3})))
        con.commit()
        con.close()
        rows = sbclean.clean_worktrees(self.home, time.time(), 7, {busy + "/src"}, False, report_kept=True)
        got = {os.path.basename(r["path"]): r for r in rows}
        self.assertIn("T3 thread", got["t3-thread"]["reason"])
        self.assertIn("in use", got["busy"]["reason"])
        self.assertFalse(got["t3-idle"].get("kept"))
        self.assertEqual(sbclean.clean_worktrees(self.home, time.time(), 0, set(), False), [])  # 0 = off


if __name__ == "__main__":
    unittest.main()
