"""Nightly self-update (lib/sharedbox-update --auto): newest release, only forward, tested before, put back on failure.
Stdlib only; a throwaway git repo stands in for UPDATE_SOURCE. No root, no network, nothing installed."""

import importlib.machinery
import importlib.util
import os
from unittest import mock
import contextlib
import io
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
import sbrecovery  # noqa: E402
# these tests are the Debian/Ubuntu updater (the 2.4 line's logic, still in this code); main itself is the NixOS
# line, whose updater on any other distro only says so (LineTests below)
LINE = upd.release_line()
upd.release_line = lambda: ""
upd.nixos = lambda: False
REAL_TAGS = upd.remote_release_tags


def git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True,
                          env=env).stdout.strip()


class UpdateCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(upd, "my_turn", lambda target: True))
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
        self.cfg = {"UPDATE_SOURCE": self.repo, "UPDATE_BRANCH": "main", "AUTO_UPDATE": "1", "HACKATHON": "",
                    "UPDATE_FOLLOW": "branch"}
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

    def release(self, tag, commit, annotated=False):
        if annotated:  # as a fetched annotated tag looks: a tag object, peeled to its commit
            obj = git(self.repo, "tag", "-a", "-m", tag, "tmp-" + tag, commit) or git(
                self.repo, "rev-parse", "tmp-" + tag)
            git(self.repo, "update-ref", upd.RELEASES + tag, obj)
        else:
            git(self.repo, "update-ref", upd.RELEASES + tag, commit)


class AutoUpdate(UpdateCase):
    """UPDATE_FOLLOW=branch: every new commit of origin/main."""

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


class Releases(UpdateCase):
    """The default: only finished vX.Y.Z releases install by themselves, never a bare commit on main."""

    def setUp(self):
        super().setUp()
        self.cfg["UPDATE_FOLLOW"] = "releases"
        self.origin_at(self.c)  # main is ahead of every release

    def test_installs_newest_release_not_main(self):
        self.installed(self.a)
        self.release("v1.0.0", self.a)
        self.release("v1.1.0", self.b)
        self.assertEqual(self.run_auto(), 0)
        self.assertEqual(self.installs, [(self.b, True)])
        self.assertEqual(self.state()["version"], "v1.1.0")
        self.assertEqual(self.state()["commit_full"], self.b)

    def test_no_release_yet_installs_nothing(self):
        self.installed(self.a)
        self.assertEqual(self.run_auto(), 0)
        self.assertEqual(self.installs, [])

    def test_prereleases_and_other_tags_skipped(self):
        self.installed(self.a)
        self.release("v1.1.0", self.b)
        self.release("v1.2.0-rc1", self.c)
        self.release("vnext", self.c)
        self.run_auto()
        self.assertEqual(self.installs, [(self.b, True)])

    def test_version_order_not_text_order(self):
        self.installed(self.a)
        self.release("v1.9.0", self.b)
        self.release("v1.10.0", self.c, annotated=True)
        self.run_auto()
        self.assertEqual(self.installs, [(self.c, True)])
        self.assertEqual(self.state()["version"], "v1.10.0")

    def test_never_back_to_an_older_release(self):
        self.installed(self.c)  # the button installed main, past the newest release
        self.release("v1.1.0", self.b)
        self.assertEqual(self.run_auto(), 0)
        self.assertEqual(self.installs, [])
        self.assertEqual(self.state()["commit_full"], self.c)

    def test_failed_release_named_by_version(self):
        self.installed(self.a)
        self.release("v1.0.0", self.a)
        self.release("v1.1.0", self.b)
        self.fail_on[self.b] = upd.UpdateError("the dashboard didn't answer after the update")
        self.assertEqual(self.run_auto(), 1)
        st = self.state()
        self.assertEqual((st["state"], st["failed_commit"], st["version"]), ("rolled_back", "v1.1.0", "v1.0.0"))



class Nightly(UpdateCase):
    """UPDATE_FOLLOW=nightly: the newest release, nightly test releases included; a stable one beats its nightlies."""

    def setUp(self):
        super().setUp()
        self.cfg["UPDATE_FOLLOW"] = "nightly"
        self.origin_at(self.c)

    def test_installs_newest_nightly(self):
        self.installed(self.a)
        self.release("v1.0.0", self.a)
        self.release("v1.1.0-nightly.20260101.4", self.b)
        self.release("v1.1.0-nightly.20260102.5", self.c)
        self.run_auto()
        self.assertEqual(self.installs, [(self.c, True)])
        self.assertEqual(self.state()["version"], "v1.1.0-nightly.20260102.5")

    def test_stable_after_its_nightlies(self):
        self.installed(self.a)
        self.release("v1.1.0-nightly.20260101.4", self.b)
        self.release("v1.1.0", self.c)
        self.release("v1.1.0-nightly.20260102.5", self.c)
        self.run_auto()
        self.assertEqual(self.installs, [(self.c, True)])
        self.assertEqual(self.state()["version"], "v1.1.0")

    def test_releases_mode_skips_nightlies(self):
        self.cfg["UPDATE_FOLLOW"] = "releases"
        self.installed(self.a)
        self.release("v1.0.0", self.b)
        self.release("v1.1.0-nightly.20260101.4", self.c)
        self.run_auto()
        self.assertEqual(self.installs, [(self.b, True)])


class ManualUpdate(UpdateCase):
    """The button / `box friends update`: installs the checkout's branch, brought up to date with origin first."""

    def setUp(self):
        super().setUp()
        self.origin = os.path.join(self.tmp, "origin.git")
        subprocess.run(["git", "clone", "-q", "--bare", self.repo, self.origin], check=True, capture_output=True)
        self.src = os.path.join(self.tmp, "checkout")
        subprocess.run(["git", "clone", "-q", self.origin, self.src], check=True, capture_output=True)
        git(self.src, "reset", "-q", "--hard", self.a)          # a checkout nobody pulled: two commits behind
        self.cfg["UPDATE_SOURCE"] = self.src
        upd.fetch_as_owner = self._orig[2]                      # the real fetch (as this account, from a folder)

    def run_manual(self):
        sys.argv = ["sharedbox-update", "ada"]
        try:
            upd.main()
            return 0
        except SystemExit as e:
            return e.code

    def test_a_checkout_behind_origin_is_fast_forwarded_and_the_newest_installed(self):
        self.installed(self.a)
        self.assertEqual(self.run_manual(), 0)
        self.assertEqual(self.installs, [(self.c, True)])
        self.assertEqual(git(self.src, "rev-parse", "HEAD"), self.c)
        self.assertEqual(self.state()["warning"], "")

    def test_local_changes_stop_it_instead_of_installing_an_old_version(self):
        self.installed(self.a)
        with open(os.path.join(self.src, "f"), "w") as f:
            f.write("edited")
        self.assertEqual(self.run_manual(), 1)
        self.assertEqual(self.installs, [])
        self.assertIn("uncommitted changes", self.state()["error"])
        self.assertEqual(git(self.src, "rev-parse", "HEAD"), self.a)

    def test_never_back_to_an_older_commit(self):
        self.installed(self.c)
        git(self.src, "remote", "remove", "origin")               # nothing to bring it up to date from
        self.assertEqual(self.run_manual(), 1)
        self.assertEqual(self.installs, [])
        self.assertIn("older than the installed", self.state()["error"])

    def test_local_commits_ahead_of_origin_are_installed(self):
        git(self.src, "reset", "-q", "--hard", self.c)
        with open(os.path.join(self.src, "g"), "w") as f:
            f.write("x")
        git(self.src, "add", "g")
        git(self.src, "commit", "-q", "-m", "local")
        ahead = git(self.src, "rev-parse", "HEAD")
        self.installed(self.c)
        self.assertEqual(self.run_manual(), 0)
        self.assertEqual(self.installs, [(ahead, True)])

    def test_unreachable_origin_or_missing_branch_installs_the_checkout_as_it_is(self):
        git(self.src, "reset", "-q", "--hard", self.c)
        self.installed(self.a)
        git(self.src, "remote", "set-url", "origin", os.path.join(self.tmp, "gone.git"))   # offline / origin gone
        self.assertEqual(self.run_manual(), 0)
        self.assertEqual(self.installs, [(self.c, True)])
        self.assertIn("couldn't get the newest treehouse", self.state()["warning"])   # shown with the result
        git(self.src, "remote", "set-url", "origin", self.origin)
        git(self.src, "checkout", "-q", "-b", "mine")                # a branch origin doesn't have
        self.cfg["UPDATE_BRANCH"] = "mine"
        self.installed(self.b)
        self.assertEqual(self.run_manual(), 0)
        self.assertEqual(self.installs[-1], (self.c, True))

    def test_branch_checked_out_in_another_worktree_is_not_moved(self):
        self.installed(self.a)
        git(self.src, "checkout", "-q", "--detach")
        git(self.src, "worktree", "add", "-q", os.path.join(self.tmp, "wt"), "main")
        self.assertEqual(self.run_manual(), 1)
        self.assertEqual(self.installs, [])
        self.assertEqual(git(self.src, "rev-parse", "refs/heads/main"), self.a)
        git(self.src, "worktree", "remove", "--force", os.path.join(self.tmp, "wt"))
        self.assertEqual(self.run_manual(), 0)                       # not checked out anywhere: fast-forwarded
        self.assertEqual(git(self.src, "rev-parse", "refs/heads/main"), self.c)
        self.assertEqual(self.installs, [(self.c, True)])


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



class NixOSUpdate(unittest.TestCase):
    """The nightly update on NixOS: a new flake lock and treehouse-switch, one linked machine at a time."""
    OLD, NEW = "a" * 40, "b" * 40

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sbupdn-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg = {"AUTO_UPDATE": "1", "HACKATHON": "", "UPDATE_FOLLOW": "releases"}
        self.lock = os.path.join(self.tmp, "flake.lock")
        self.write_lock(self.OLD)
        self.last = os.path.join(self.tmp, "last.json")
        self.gate_rc, self.switch_rc, self.switch_state, self.ran = 0, 0, "done", []
        open(os.path.join(self.tmp, "sharedbox-recovery"), "w").close()
        for what in (mock.patch.object(upd, "STATUS", os.path.join(self.tmp, "update.json")),
                     mock.patch.object(upd, "NIXOS_FLAKE", self.tmp), mock.patch.object(upd, "SWITCH_LAST", self.last),
                     mock.patch.object(upd, "nixos", lambda: True), mock.patch.object(upd.subprocess, "run", self.run_cmd),
                     mock.patch.object(upd, "remote_release_tags",
                                       lambda repo, nightly: {"nixos-v3.0.0": self.OLD, "nixos-v3.1.0": self.NEW}),
                     mock.patch.object(sb, "STATE_DIR", self.tmp), mock.patch.object(sb, "LIB_DIR", self.tmp),
                     mock.patch.object(upd, "running_commit", lambda: ""),
                     mock.patch.object(upd.sbbusy, "wait_quiet", lambda *a: []),   # test_update_order.py has the real one
                     mock.patch.object(sb, "load_config", lambda *a, **k: dict(self.cfg)),
                     mock.patch.object(sb, "log_event", lambda *a, **k: None)):
            what.start()
            self.addCleanup(what.stop)

    def write_lock(self, rev):
        sb.write_json(self.lock, {"nodes": {"treehouse": {"locked": {"rev": rev}}}})

    def run_cmd(self, cmd, **kw):
        name = os.path.basename(cmd[0])
        if cmd[1:2] == ["build"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        self.ran.append(name)
        rc = 0
        if name == "sharedbox-recovery":
            self.assertEqual(cmd[1:], ["update-gate", "--target", self.NEW])
            rc = self.gate_rc
        elif name == "nix":
            self.write_lock(self.NEW)
        elif name == "treehouse-switch":
            rc = self.switch_rc
            self.during = self.state()
            if self.switch_state:
                sb.write_json(self.last, {"state": self.switch_state, "started": int(upd.time.time())})
        return subprocess.CompletedProcess(cmd, rc, "", "")

    def state(self):
        return sb.read_json(upd.STATUS, {})

    def update(self, *args):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["sharedbox-update", *(args or ["--auto"])]), contextlib.redirect_stdout(out):
            try:
                upd.main()
                return 0, out.getvalue()
            except SystemExit as e:
                return e.code, out.getvalue()

    def rev(self):
        return sb.read_json(self.lock)["nodes"]["treehouse"]["locked"]["rev"]

    def test_waits_for_its_turn_then_installs(self):
        self.assertEqual(self.update()[0], 0)
        self.assertEqual(self.ran, ["sharedbox-recovery", "nix", "treehouse-switch"])
        self.assertEqual((self.state()["state"], self.state()["commit_full"]), ("done", self.NEW))
        self.assertEqual(self.during["target"], self.NEW[:12])   # what the machine after this one compares

    def test_a_hand_deployed_commit_only_moves_to_a_release_that_contains_it(self):
        self.write_lock("c" * 40)
        # what an earlier update recorded says nothing about a commit deployed by hand since
        sb.write_json(upd.STATUS, {"version": "nixos-v3.0.0", "commit_full": self.OLD})
        asked = []
        for has_it in (False, True):
            self.ran.clear()
            with mock.patch.object(upd, "contains", lambda *a: asked.append(a) or has_it):
                rc, out = self.update()
            self.assertEqual((rc, "treehouse-switch" in self.ran, "update" in sbrecovery.read_waits(self.tmp)), (0, has_it, not has_it))
        self.assertEqual(asked[0], ("mh-anwar/treehouse", "c" * 40, self.NEW))

    def test_old_ubuntu_line_settings_change_nothing(self):
        """UPDATE_SOURCE and UPDATE_BRANCH named a checkout of the Debian/Ubuntu line: neither is read here, and that
        line's newer tags aren't candidates."""
        self.cfg.update(UPDATE_SOURCE="/nonexistent/checkout", UPDATE_BRANCH="release/2.4", UPDATE_FOLLOW="branch")
        for args in ((), ("ada",)):
            self.write_lock(self.OLD)
            self.ran.clear()
            self.assertEqual(self.update(*args)[0], 0)
            self.assertNotIn("git", self.ran)
            self.assertEqual(self.rev(), self.NEW)
        listing = "".join(f"{c * 40}\trefs/tags/{t}\n" for c, t in (("d", "v9.9.9"), ("e", "nixos-v3.0.0"), ("f", "v2.4.2")))
        with mock.patch.object(upd.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, listing, "")):
            self.assertEqual(REAL_TAGS("mh-anwar/treehouse", False), {"nixos-v3.0.0": "e" * 40})

    def test_not_its_turn_changes_nothing(self):
        self.gate_rc = 75
        rc, out = self.update()
        self.assertEqual((rc, self.ran, self.rev()), (0, ["sharedbox-recovery"], self.OLD))
        self.assertIn("not tonight", out)

    def test_the_button_doesnt_wait(self):
        self.gate_rc = 75
        self.assertEqual(self.update("ada")[0], 0)
        self.assertEqual(self.ran, ["nix", "treehouse-switch"])

    def test_waits_during_planned_maintenance(self):
        os.makedirs(os.path.join(self.tmp, "recovery"))
        now = int(upd.time.time())
        sb.write_json(os.path.join(self.tmp, "recovery", "maintenance.json"), {"at": now, "until": now + 3600, "why": "disk"})
        rc, out = self.update()
        self.assertEqual((rc, self.ran), (0, []))
        self.assertIn("planned maintenance", out)

    def test_a_version_switched_back_stops_the_machines_after_it(self):
        import sbrecovery as rec
        self.switch_rc, self.switch_state = 1, "rolled-back"
        self.assertEqual(self.update()[0], 1)
        st = self.state()
        self.assertEqual((st["state"], self.rev()), ("rolled_back", self.OLD))
        now = upd.time.time()
        self.assertEqual(rec.update_verdict({"update": st}, self.NEW, now, now)[0], "stop")
        # the next night treehouse-switch refuses that version without trying it: still the same answer
        self.switch_state = None
        sb.write_json(self.last, {"state": "rolled-back", "started": 1})
        self.assertEqual(self.update()[0], 1)
        self.assertEqual(self.state()["state"], "rolled_back")

    def test_a_build_that_fails_here_doesnt_stop_the_others(self):
        import sbrecovery as rec
        self.switch_rc, self.switch_state = 1, None
        self.assertEqual(self.update()[0], 1)
        st = self.state()
        self.assertEqual((st["state"], self.rev()), ("failed", self.OLD))
        self.assertNotIn("switched back", st["error"])
        now = upd.time.time()
        self.assertEqual(rec.update_verdict({"update": st}, self.NEW, now, now)[0], "go")


class UpdateButton(unittest.TestCase):
    """A machine set up with treehouse-setup has no UPDATE_SOURCE (its releases come from the flake's input): the
    owner still gets the button, and it starts the update."""

    def test_no_checkout_needed(self):
        import sbadmincore
        import sbwebowner
        ran = []

        def run(cmd, **kw):
            ran.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(sb, "STATE_DIR", d), \
                mock.patch.object(sb, "log_event", lambda *a, **k: None), mock.patch.object(sbadmincore, "run", run), \
                mock.patch.dict(sbwebowner.CFG, {"UPDATE_SOURCE": ""}):
            self.assertIn("[self-update]", sbwebowner.update_section(lambda action, label, **kw: f"[{action}]"))
            self.assertTrue(sbadmincore.start_update({"UPDATE_SOURCE": ""}, "ada")["ok"])
        self.assertEqual(ran[0][-2:], [os.path.join(sb.LIB_DIR, "sharedbox-update"), "ada"])


class LineTests(unittest.TestCase):
    def test_main_is_the_nixos_line(self):
        self.assertEqual(LINE, "nixos")

    def test_other_distros_stay_on_their_line(self):
        out = io.StringIO()
        saved = upd.release_line, upd.status
        upd.release_line, upd.status = (lambda: "nixos"), (lambda **kw: None)
        try:
            with mock.patch.object(sys, "argv", ["sharedbox-update", "--auto"]), \
                    contextlib.redirect_stdout(out):
                upd.main()
        finally:
            upd.release_line, upd.status = saved
        self.assertIn("NixOS only", out.getvalue())
        self.assertEqual(len(out.getvalue().strip().splitlines()), 1)

if __name__ == "__main__":
    unittest.main()
