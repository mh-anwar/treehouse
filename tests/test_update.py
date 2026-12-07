"""Nightly self-update (lib/sharedbox-update --auto): only forward, tested before, put back on failure.
Stdlib only; a throwaway git repo stands in for UPDATE_SOURCE. No root, no network, nothing installed."""

import importlib.machinery
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)

_loader = importlib.machinery.SourceFileLoader("sbupdate_t", os.path.join(LIB, "sharedbox-update"))
upd = importlib.util.module_from_spec(importlib.util.spec_from_loader("sbupdate_t", _loader))
_loader.exec_module(upd)
sb = upd.sb


def git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True,
                          env=env).stdout.strip()


class AutoUpdate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sbupd-")
        self.repo = os.path.join(self.tmp, "treehouse")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q", "-b", "main")
        self.commits = []
        for i in range(3):
            with open(os.path.join(self.repo, "f"), "w") as f:
                f.write(str(i))
            git(self.repo, "add", "f")
            git(self.repo, "commit", "-q", "-m", f"c{i}")
            self.commits.append(git(self.repo, "rev-parse", "HEAD"))
        self.a, self.b, self.c = self.commits
        self.cfg = {"UPDATE_SOURCE": self.repo, "UPDATE_BRANCH": "main", "AUTO_UPDATE": "1", "HACKATHON": ""}
        self.installs, self.fail_on = [], {}
        self._orig = (upd.STATUS, upd.sb.load_config, upd.fetch_as_owner, upd.install, upd.sync_rules,
                      sb.log_event, sys.argv)
        upd.STATUS = os.path.join(self.tmp, "update.json")
        upd.sb.load_config = lambda *a, **k: dict(self.cfg)
        upd.fetch_as_owner = lambda src, branch: None
        upd.sync_rules = lambda cfg: None
        sb.log_event = lambda *a, **k: None

        def fake_install(cfg, src, commit, test=True):
            self.installs.append((commit, test))
            err = self.fail_on.get(commit)
            if err:
                raise err
        upd.install = fake_install

    def tearDown(self):
        (upd.STATUS, upd.sb.load_config, upd.fetch_as_owner, upd.install, upd.sync_rules, sb.log_event,
         sys.argv) = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def origin_at(self, commit):
        git(self.repo, "update-ref", "refs/remotes/origin/main", commit)

    def installed(self, commit):
        sb.write_json(upd.STATUS, {"state": "done", "commit": commit[:12], "commit_full": commit})

    def run_auto(self):
        sys.argv = ["sharedbox-update", "--auto"]
        try:
            upd.main()
            return 0
        except SystemExit as e:
            return e.code

    def state(self):
        return sb.read_json(upd.STATUS, {})

    def test_installs_newer_origin(self):
        self.installed(self.a)
        self.origin_at(self.c)
        self.assertEqual(self.run_auto(), 0)
        self.assertEqual(self.installs, [(self.c, True)])
        self.assertEqual(self.state()["state"], "done")
        self.assertEqual(self.state()["commit_full"], self.c)

    def test_short_commit_from_older_status_is_understood(self):
        sb.write_json(upd.STATUS, {"state": "done", "commit": self.b[:7]})
        self.origin_at(self.b)
        self.assertEqual(self.run_auto(), 0)
        self.assertEqual(self.installs, [])

    def test_nothing_new(self):
        self.installed(self.c)
        self.origin_at(self.c)
        self.assertEqual(self.run_auto(), 0)
        self.assertEqual(self.installs, [])

    def test_never_goes_backwards(self):
        self.installed(self.c)
        self.origin_at(self.a)
        self.assertEqual(self.run_auto(), 0)
        self.assertEqual(self.installs, [])
        self.assertEqual(self.state()["commit_full"], self.c)

    def test_owner_branch_and_worktree_untouched(self):
        self.installed(self.a)
        git(self.repo, "reset", "-q", "--hard", self.b)
        self.origin_at(self.c)
        self.run_auto()
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.b)

    def test_broken_install_puts_previous_back(self):
        self.installed(self.a)
        self.origin_at(self.c)
        self.fail_on[self.c] = upd.UpdateError("the dashboard didn't answer after the update")
        self.assertEqual(self.run_auto(), 1)
        self.assertEqual(self.installs, [(self.c, True), (self.a, False)])
        st = self.state()
        self.assertEqual(st["state"], "rolled_back")
        self.assertEqual(st["commit_full"], self.a)
        self.assertEqual(st["failed_commit"], self.c[:12])

    def test_failed_tests_change_nothing(self):
        self.installed(self.a)
        self.origin_at(self.c)
        self.fail_on[self.c] = upd.NothingChanged("its tests failed, so nothing was changed")
        self.assertEqual(self.run_auto(), 1)
        self.assertEqual(self.installs, [(self.c, True)])
        self.assertEqual(self.state()["state"], "failed")
        self.assertEqual(self.state()["commit_full"], self.a)

    def test_rollback_failure_is_reported(self):
        self.installed(self.a)
        self.origin_at(self.c)
        self.fail_on[self.c] = upd.UpdateError("install failed")
        self.fail_on[self.a] = upd.UpdateError("install failed again")
        self.assertEqual(self.run_auto(), 1)
        self.assertEqual(self.state()["state"], "failed")
        self.assertIn("also failed", self.state()["error"])

    def test_off_and_hackathon_skip(self):
        self.installed(self.a)
        self.origin_at(self.c)
        self.cfg["AUTO_UPDATE"] = "0"
        self.run_auto()
        self.cfg.update(AUTO_UPDATE="1", HACKATHON="1")
        self.run_auto()
        self.assertEqual(self.installs, [])

    def test_no_source_skips(self):
        self.cfg["UPDATE_SOURCE"] = ""
        self.assertEqual(self.run_auto(), 0)
        self.assertEqual(self.installs, [])


class Preflight(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="sbpre-")
        os.makedirs(os.path.join(self.root, "lib"))
        for sh in ("install.sh", "uninstall.sh"):
            with open(os.path.join(self.root, sh), "w") as f:
                f.write("#!/bin/bash\necho ok\n")
        with open(os.path.join(self.root, "lib", "sbx.py"), "w") as f:
            f.write("X = 1\n")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_clean_tree_passes(self):
        upd.preflight(self.root)  # no tests/ folder: parse checks only

    def test_shell_syntax_error_stops_it(self):
        with open(os.path.join(self.root, "install.sh"), "w") as f:
            f.write("#!/bin/bash\nif then fi\n")
        with self.assertRaises(upd.NothingChanged):
            upd.preflight(self.root)

    def test_python_syntax_error_stops_it(self):
        with open(os.path.join(self.root, "lib", "sharedbox-x"), "w") as f:
            f.write("#!/usr/bin/python3 -I\ndef broken(:\n")
        with self.assertRaises(upd.NothingChanged):
            upd.preflight(self.root)


if __name__ == "__main__":
    unittest.main()
