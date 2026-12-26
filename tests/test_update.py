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


class Machine(unittest.TestCase):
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
            self.assertEqual(cmd[1:3], ["update-gate", "--target"])
            rc = self.gate_rc
        elif name == "nix":
            self.write_lock(cmd[-1].rsplit("/", 1)[-1])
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


class NixOSUpdate(Machine):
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
            got = upd.remote_release_tags("example/treehouse", nightly)[0]
            self.assertEqual(max(got, key=lambda t: upd.nixos_version_key(t, nightly)), want, tags)

    def test_an_annotated_tag_is_its_commit(self):
        self.tags = {"nixos-v3.1.0": "c" * 40, "nixos-v3.1.0^{}": self.NEW}
        self.assertEqual(upd.remote_release_tags("example/treehouse", False), ({"nixos-v3.1.0": self.NEW}, {}))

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


class Withdrawn(Machine):
    """A tag <release>-withdrawn on the release's own commit takes it back."""
    V310, V311, V312 = "a" * 40, "b" * 40, "c" * 40

    def setUp(self):
        super().setUp()
        self.tags = {"nixos-v3.0.0": "0" * 40, "nixos-v3.1.0": self.V310, "nixos-v3.1.1": self.V311}
        self.share = os.path.join(self.tmp, "share")
        os.makedirs(self.share)
        self.floor("3.1.0")
        self.asked = []
        for what in (mock.patch.object(upd, "withdrawal_reason", lambda repo, obj: self.asked.append(obj) or "It loses mail."),
                     mock.patch.object(sb, "SHARE_DIR", self.share)):
            what.start()
            self.addCleanup(what.stop)

    def floor(self, v):
        with open(os.path.join(self.share, "update-floor"), "w") as f:
            f.write(v + "\n")

    def on(self, rev, version, **kw):
        self.write_lock(rev)
        sb.write_json(upd.STATUS, {"state": "done", "version": version, "commit_full": rev, "commit": rev[:12], **kw})

    def withdraw(self, tag, commit=""):
        self.tags[tag + "-withdrawn"] = commit or self.tags[tag]

    def waits(self):
        return (sbrecovery.read_waits(self.tmp).get("update") or {}).get("why", "")

    def test_one_that_isnt_installed_is_skipped_and_the_next_one_goes_on(self):
        self.withdraw("nixos-v3.1.1")
        self.on(self.V310, "nixos-v3.1.0", state="rolled_back", failed_commit="nixos-v3.1.1", broke=self.V311[:12], error="x")
        sbrecovery.note_wait(self.tmp, "update", "3.1.1 would stop running containers", "x", upd.time.time())
        for _ in range(2):
            self.assertEqual((self.update()[0], self.ran), (0, []))
        st = self.state()                                       # nothing still speaks of it as something to install
        self.assertEqual((st["state"], st["failed_commit"], st["error"], self.waits()), ("done", "", "", ""))
        self.assertEqual((st["withdrawn"]["tag"], st["withdrawn"]["here"]), ("nixos-v3.1.1", False))
        self.assertEqual(len(self.asked), 1)                    # why: asked once, kept with the record
        self.tags["nixos-v3.1.2"] = self.V312
        self.assertEqual((self.update()[0], self.rev(), self.state()["withdrawn"]), (0, self.V312, {}))

    def test_a_machine_on_it_goes_back_through_the_same_switch(self):
        self.withdraw("nixos-v3.1.1")
        self.on(self.V311, "nixos-v3.1.1")
        rc, out = self.update()
        self.assertEqual((rc, self.ran), (0, ["sharedbox-recovery", "nix", "treehouse-switch"]), out)
        self.assertEqual((self.rev(), self.state()["version"], self.state()["withdrawn"]["here"]), (self.V310, "nixos-v3.1.0", False))
        self.ran.clear()
        self.assertEqual((self.update()[0], self.ran), (0, []))   # and stays there

    def test_forward_is_better_than_back(self):
        self.tags["nixos-v3.1.2"] = self.V312
        self.withdraw("nixos-v3.1.1")
        self.on(self.V311, "nixos-v3.1.1")
        self.assertEqual((self.update()[0], self.rev(), self.state().get("withdrawn", {})), (0, self.V312, {}))

    def test_never_below_the_floor_of_anything_that_ran_here(self):
        self.withdraw("nixos-v3.1.1")
        for here, before in (("3.1.1", ""), ("3.1.0", "3.1.1")):   # its own, or that of a later one it went back from
            self.floor(here)
            self.on(self.V311, "nixos-v3.1.1", floor=before)
            self.ran.clear()
            self.assertEqual((self.update()[0], self.ran, self.rev()), (0, [], self.V311))
            self.assertIn("3.1.1, which runs here, was withdrawn (It loses mail.)", self.waits())
            self.assertEqual((self.state()["withdrawn"]["here"], self.state()["floor"]), (True, "3.1.1"))
        os.remove(os.path.join(self.share, "update-floor"))         # a release that names none: never back
        self.on(self.V311, "nixos-v3.1.1")
        self.assertEqual((self.update()[0], self.ran), (0, []))

    def test_not_back_to_a_nightly_from_before_the_floor(self):
        self.cfg["UPDATE_FOLLOW"] = "nightly"
        old, new = "nixos-v3.1.0-nightly.20270101.1", "nixos-v3.1.0-nightly.20270102.2"
        self.tags = {old: self.V310, new: self.V311}
        self.withdraw(new)
        self.on(self.V311, new)
        self.assertEqual((self.update()[0], self.ran), (0, []))

    def test_only_the_very_commit_of_a_release_can_be_withdrawn(self):
        self.on(self.V310, "nixos-v3.1.0")
        self.withdraw("nixos-v3.1.1", "d" * 40)                   # another commit
        for ahead in ("nixos-v3.1.2-withdrawn", "nixos-v4.0.0-withdrawn"):   # before there is a release to withdraw
            self.tags[ahead] = "d" * 40
        self.assertEqual((self.update()[0], self.rev()), (0, self.V311))
        self.tags["nixos-v3.1.2"] = self.V312
        self.assertEqual((self.update()[0], self.rev()), (0, self.V312))

    def test_an_annotated_withdrawal_is_the_commit_it_points_at(self):
        self.tags.update({"nixos-v3.1.1-withdrawn": "e" * 40, "nixos-v3.1.1-withdrawn^{}": self.V311})
        self.assertEqual(upd.remote_release_tags("example/treehouse", False)[1], {"nixos-v3.1.1": "e" * 40})

    def test_held_back_for_two_weeks_is_said(self):
        self.withdraw("nixos-v3.1.1")
        self.on(self.V310, "nixos-v3.1.0")
        self.update()
        self.assertEqual(self.waits(), "")
        st = self.state()
        sb.write_json(upd.STATUS, {**st, "withdrawn": {**st["withdrawn"], "since": st["withdrawn"]["since"] - 15 * 86400}})
        self.tags["nixos-v3.1.2"] = self.V312                     # the next one is withdrawn as well: still the same wait
        self.withdraw("nixos-v3.1.2")
        self.update()
        self.assertIn("3.1.2 was withdrawn, and for two weeks nothing newer came", self.waits())

    def test_github_away_changes_nothing(self):
        self.withdraw("nixos-v3.1.1")
        self.on(self.V311, "nixos-v3.1.1")
        with mock.patch.object(upd, "remote_release_tags", side_effect=upd.UpdateError("no answer")):
            self.assertEqual((self.update()[0], self.ran, self.rev()), (1, [], self.V311))

    def test_withdrawn_or_unknown_right_before_the_switch(self):
        real = upd.remote_release_tags
        for late, waits in ((lambda: self.withdraw("nixos-v3.1.1"), False), (None, True)):
            self.tags = {"nixos-v3.1.0": self.V310, "nixos-v3.1.1": self.V311}
            self.on(self.V310, "nixos-v3.1.0")
            asked = []

            def listing(*a):
                asked.append(a)
                if len(asked) == 2:
                    if not late:
                        raise upd.UpdateError("no answer")
                    late()
                return real(*a)
            self.ran.clear()
            with mock.patch.object(upd, "remote_release_tags", listing):
                self.assertEqual(self.update()[0], 0)
            self.assertEqual((self.rev(), "treehouse-switch" in self.ran, self.state()["state"]), (self.V310, False, "done"))
            self.assertEqual("GitHub" in self.waits(), waits)

    def test_much_older_packages_are_no_way_back(self):
        lock = lambda rev, day: {"nodes": {"treehouse": {"locked": {"rev": rev}}, "nixpkgs": {"locked": {  # noqa: E731
            "repo": "nixpkgs", "owner": "NixOS", "lastModified": day * 86400}}}}
        self.withdraw("nixos-v3.1.1")
        for days, back in ((20, True), (22, False)):
            self.on(self.V311, "nixos-v3.1.1")
            sb.write_json(self.lock, lock(self.V311, 100))
            with mock.patch.object(self, "write_lock", lambda rev: sb.write_json(self.lock, lock(rev, 100 - days))):
                self.assertEqual(self.update()[0], 0)
            self.assertEqual(self.rev(), self.V310 if back else self.V311)
        self.assertIn("too old to go back to", self.waits())

    def test_the_lock_names_the_better_one_but_the_withdrawn_one_runs(self):
        self.withdraw("nixos-v3.1.1")
        self.on(self.V311, "nixos-v3.1.1")
        self.write_lock(self.V310)
        with mock.patch.object(upd, "running_commit", lambda: self.V311[:7]):
            self.assertEqual(self.update()[0], 0)
        self.assertIn("treehouse-switch", self.ran)

    def test_the_reason_is_only_text(self):
        class Answer(io.BytesIO):
            status = 200
        with mock.patch.object(upd.urllib.request, "urlopen", lambda *a, **k: Answer(b'{"message": "It \\u001b[31mloses mail.\\nmore"}')):
            self.assertNotIn("\x1b", WHY("example/treehouse", "e" * 40))
        with mock.patch.object(upd.urllib.request, "urlopen", side_effect=OSError):
            self.assertEqual(WHY("example/treehouse", "e" * 40), "")


WHY = upd.withdrawal_reason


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
            for w, want in (({"tag": "nixos-v3.1.1", "here": True, "why": "It loses <mail>"},
                             "<b>Version 3.1.1 was withdrawn.</b> It loses &lt;mail&gt;. The best"),
                            ({"tag": "nixos-v3.1.1", "here": False}, "Version 3.1.1 was withdrawn, so this machine doesn't install it."), ({}, "")):
                sb.write_json(os.path.join(d, "update.json"), {"state": "done", "version": "nixos-v3.1.0", "withdrawn": w})
                got = sbwebowner.update_section(lambda *a, **k: "")
                self.assertTrue(want in got if want else "withdrawn" not in got, got)
        self.assertEqual(ran[0][-2:], [os.path.join(sb.LIB_DIR, "sharedbox-update"), "ada"])


if __name__ == "__main__":
    unittest.main()
