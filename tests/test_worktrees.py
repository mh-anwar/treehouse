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
from unittest import mock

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
        paths = mock.patch.object(sbclean, "my_paths", return_value=set())
        paths.start()
        self.addCleanup(paths.stop)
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
        for rel in ("node_modules/.package-lock.json", "node_modules/x/index.js"):
            with open(os.path.join(clean, rel), "w") as f:
                f.write("{}")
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

    def test_shared_files_count_only_when_the_last_link_goes(self):
        # Older tests checked which worktrees went away, not what space came back.
        for name in ("shared", "retained"):
            with open(os.path.join(self.repo, name), "wb") as f:
                f.write(b"x" * 65536)
        git(self.repo, "add", "shared", "retained")
        git(self.repo, "commit", "-qm", "shared packages")
        git(self.repo, "push", "-q", "origin", "main")
        a, b = self.wt("a"), self.wt("b")
        for path, source, name in ((b, a, "shared"), (a, self.repo, "retained"), (b, self.repo, "retained")):
            os.unlink(os.path.join(path, name))
            os.link(os.path.join(source, name), os.path.join(path, name))
        for path in (a, b, os.path.join(self.repo, ".git", "worktrees")):
            age(path)
        # Both checkout copies of "shared" go. A third link to "retained" stays in the main repo.
        expected = sum(os.stat(os.path.join(path, name)).st_blocks * 512 for path, name in
                       ((a, "shared"), (a, ".git"), (b, ".git"), (a, ".gitignore"), (b, ".gitignore")))
        for dry in (True, False):
            rows = sbclean.clean_worktrees(self.home, time.time(), 7, set(), dry)
            self.assertEqual(sum(row["bytes"] for row in rows), expected, dry)

    def test_uncertain_or_hidden_data_and_service_pins_stay(self):
        missing = self.wt("missing", base=os.path.join(self.home, ".t3", "worktrees", "app"))
        hidden = self.wt("hidden")
        git(hidden, "update-index", "--assume-unchanged", ".gitignore")
        with open(os.path.join(hidden, ".gitignore"), "a") as f:
            f.write("hidden changes")
        ignored = self.wt("ignored")
        os.makedirs(os.path.join(ignored, "node_modules"))
        open(os.path.join(ignored, "node_modules", ".package-lock.json"), "w").close()
        with open(os.path.join(ignored, "node_modules", "local.db"), "w") as f:
            f.write("unique")
        pinned = self.wt("pinned")
        units = os.path.join(self.home, ".config/systemd/user")
        os.makedirs(units)
        with open(os.path.join(units, "sb-app.service"), "w") as f:
            f.write(f"WorkingDirectory={pinned}\n")
        for path in (missing, hidden, ignored, pinned):
            age(path)
        age(os.path.join(self.repo, ".git", "worktrees"))
        got = self.run_clean()
        self.assertIn("couldn't be read", got["missing"])
        self.assertIn("aren't committed", got["hidden"])
        self.assertIn("ignored files", got["ignored"])
        self.assertIn("in use", got["pinned"])
        self.assertTrue(all(os.path.isdir(p) for p in (missing, hidden, ignored, pinned)))

    def test_activity_appearing_during_size_scan_keeps_worktree(self):
        path = self.wt("late")
        age(path)
        age(os.path.join(self.repo, ".git", "worktrees"))
        with mock.patch.object(sbclean, "my_paths", return_value={path + "/src"}):
            self.assertIn("in use", self.run_clean()["late"])
        self.assertTrue(os.path.isdir(path))

    def test_tracked_edits_and_unfinished_git_operations_stay(self):
        dirty, staged, rebasing = (self.wt(name) for name in ("dirty", "staged", "rebasing"))
        for path in (dirty, staged):
            with open(os.path.join(path, ".gitignore"), "a") as f:
                f.write("draft\n")
        git(staged, "add", ".gitignore")
        metadata = os.path.join(self.repo, ".git", "worktrees")
        os.mkdir(os.path.join(metadata, "rebasing", "rebase-merge"))
        for path in (dirty, staged, rebasing, metadata):
            age(path)
        got = self.run_clean()
        self.assertIn("aren't committed", got["dirty"])
        self.assertIn("aren't committed", got["staged"])
        self.assertIn("half done", got["rebasing"])
        self.assertTrue(all(os.path.isdir(p) for p in (dirty, staged, rebasing)))

    def recent_threads(self, *paths):
        db = os.path.join(self.home, ".t3", "userdata", "statev2.sqlite")
        os.makedirs(os.path.dirname(db))
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, updated_at TEXT, "
                    "deleted_at TEXT, payload_json TEXT)")
        now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        con.executemany("INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, NULL, ?)",
                        [(f"t{i}", now, json.dumps({"worktreePath": path})) for i, path in enumerate(paths)])
        con.commit()
        con.close()

    def test_in_use_or_recent_t3_thread_keeps_it(self):
        t3 = self.wt("t3-thread", base=os.path.join(self.home, ".t3", "worktrees", "app"))
        idle = self.wt("t3-idle", base=os.path.join(self.home, ".t3", "worktrees", "app"))
        busy = self.wt("busy")
        existing = self.wt("existing")
        for p in (t3, idle, busy, existing):
            age(p)
        age(os.path.join(self.repo, ".git", "worktrees"))
        self.recent_threads(t3, existing)
        self.assertIn("T3 thread", self.run_clean(dry=True)["existing"])
        rows = sbclean.clean_worktrees(self.home, time.time(), 7, {busy + "/src"}, False, report_kept=True)
        got = {os.path.basename(r["path"]): r for r in rows}
        self.assertIn("T3 thread", got["t3-thread"]["reason"])
        self.assertIn("T3 thread", got["existing"]["reason"])
        self.assertTrue(os.path.isdir(existing))
        self.assertIn("in use", got["busy"]["reason"])
        self.assertFalse(got["t3-idle"].get("kept"))
        self.assertEqual(sbclean.clean_worktrees(self.home, time.time(), 0, set(), False), [])  # 0 = off

    def test_t3_opens_existing_worktree_during_size_scan(self):
        path = self.wt("late", base=os.path.join(self.home, ".codex", "worktrees", "app"))
        age(path)
        age(os.path.join(self.repo, ".git", "worktrees"))
        measure = sbclean.freeable_size

        def open_thread(tree, **kwargs):
            size = measure(tree, **kwargs)
            self.recent_threads(tree)
            return size

        with mock.patch.object(sbclean, "freeable_size", side_effect=open_thread):
            self.assertIn("T3 thread", self.run_clean()["late"])
        self.assertTrue(os.path.isdir(path))

    def test_unreadable_thread_list_protects_existing_worktree(self):
        path = self.wt("existing")
        age(path)
        age(os.path.join(self.repo, ".git", "worktrees"))
        self.recent_threads(path)
        with mock.patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError("busy")):
            self.assertIn("couldn't be read", self.run_clean()["existing"])
        self.assertTrue(os.path.isdir(path))


if __name__ == "__main__":
    unittest.main()
