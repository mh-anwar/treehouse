"""lib/sharedbox-update: the newest release, only forward, one linked machine at a time, the lock put back when it
fails. Stdlib only; nix, treehouse-switch and GitHub are faked. No root, no network, nothing installed."""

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
        self.tags = {"nixos-v3.0.0": self.OLD, "nixos-v3.1.0": self.NEW}
        self.gate_rc, self.switch_rc, self.switch_state, self.ran = 0, 0, "done", []
        open(os.path.join(self.tmp, "sharedbox-recovery"), "w").close()
        for what in (mock.patch.object(upd, "STATUS", os.path.join(self.tmp, "update.json")),
                     mock.patch.object(upd, "NIXOS_FLAKE", self.tmp), mock.patch.object(upd, "SWITCH_LAST", self.last),
                     mock.patch.object(upd, "nixos", lambda: True), mock.patch.object(upd.subprocess, "run", self.run_cmd),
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
        if name == "git":
            self.assertEqual(cmd[1:3], ["ls-remote", "--tags"])
            return subprocess.CompletedProcess(cmd, 0, "".join(f"{c}\trefs/tags/{t}\n" for t, c in self.tags.items()), "")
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
        """UPDATE_SOURCE and UPDATE_BRANCH named a checkout of the Debian/Ubuntu line, which a machine moved in place
        still has in its settings: neither is read here."""
        self.cfg.update(UPDATE_SOURCE="/nonexistent/checkout", UPDATE_BRANCH="release/2.4", UPDATE_FOLLOW="branch")
        self.tags["v9.9.9"] = "d" * 40
        for args in ((), ("ada",)):
            self.write_lock(self.OLD)
            self.assertEqual(self.update(*args)[0], 0)
            self.assertEqual(self.rev(), self.NEW)

    def test_which_release_is_the_newest(self):
        for tags, nightly, want in (
                (("nixos-v3.9.0", "nixos-v3.10.0"), False, "nixos-v3.10.0"),                        # numbers, not text
                (("nixos-v3.1.0", "nixos-v3.2.0-rc1", "v4.0.0", "installs"), False, "nixos-v3.1.0"),
                (("nixos-v3.1.0", "nixos-v3.2.0-nightly.20261222.7"), False, "nixos-v3.1.0"),
                (("nixos-v3.1.0", "nixos-v3.2.0-nightly.20261222.7"), True, "nixos-v3.2.0-nightly.20261222.7"),
                (("nixos-v3.2.0", "nixos-v3.2.0-nightly.20261222.7"), True, "nixos-v3.2.0")):       # after its nightlies
            self.tags = {t: self.NEW for t in tags}
            got = upd.remote_release_tags("example/treehouse", nightly)
            self.assertEqual(max(got, key=lambda t: upd.nixos_version_key(t, nightly)), want, tags)

    def test_an_annotated_tag_is_its_commit(self):
        self.tags = {"nixos-v3.1.0": "c" * 40, "nixos-v3.1.0^{}": self.NEW}
        self.assertEqual(upd.remote_release_tags("example/treehouse", False), {"nixos-v3.1.0": self.NEW})

    def test_nothing_newer_installs_nothing(self):
        for tags in ({}, {"nixos-v3.0.0": self.OLD}):
            self.tags = tags
            self.assertEqual((self.update()[0], self.ran), (0, []))

    def test_never_back_to_an_older_release(self):
        self.tags = {"nixos-v3.1.0": self.NEW}
        sb.write_json(upd.STATUS, {"state": "done", "version": "nixos-v3.2.0", "commit_full": self.OLD})
        rc, out = self.update()
        self.assertEqual((rc, self.ran), (0, []))
        self.assertIn("doesn't follow", out)

    def test_off_and_hackathon_skip_the_night_but_not_the_button(self):
        for k, v in (("AUTO_UPDATE", "0"), ("HACKATHON", "1")):
            with mock.patch.dict(self.cfg, {k: v}):
                self.assertEqual((self.update()[0], self.ran), (0, []))
                self.assertEqual(self.update("ada")[0], 0)
            self.assertEqual(self.ran, ["nix", "treehouse-switch"])
            self.ran.clear()
            self.write_lock(self.OLD)
            os.remove(upd.STATUS)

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


if __name__ == "__main__":
    unittest.main()
