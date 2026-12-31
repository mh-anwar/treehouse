"""Nightly updates across linked machines, with the real gate (sharedbox-recovery update-gate), the real updater
(sharedbox-update --auto) and the real restart (sharedbox-janitor reboot): one machine at a time, a machine that stops
answering, a version that doesn't start. Only the network, the clock and the commands are made up.
    python3 -m unittest tests.test_update_order -v"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, os.path.join(ROOT, "tests"))
import sbtestenv  # noqa: E402,F401
import sbbusy  # noqa: E402
import sbcommon as sb  # noqa: E402
import sbdistro  # noqa: E402
import sbrecovery as rec  # noqa: E402


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(m)
    return m


recovery = load("sbrecovery_order_t", os.path.join(LIB, "sharedbox-recovery"))
upd = load("sbupdate_order_t", os.path.join(LIB, "sharedbox-update"))
jan = load("sbjanitor_order_t", os.path.join(LIB, "sharedbox-janitor"))
switch = load("treehouse_switch_t", os.path.join(ROOT, "nix", "tools", "treehouse-switch"))
OLD, NEW = "a" * 40, "b" * 40
T0 = 1_800_000_000
MIN = 60
# written in another order on purpose: the turns go by name
BOXES = {"oakbox": "100.64.0.3", "birchbox": "100.64.0.2", "elmbox": "100.64.0.4"}


class Fleet(unittest.TestCase):
    """This machine is oakbox; before it comes birchbox and elmbox, after it nobody."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sborder-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.now, self.alerts, self.me = T0, [], "oakbox"
        self.peers = {"birchbox": lambda t: {"auto": False}, "elmbox": lambda t: {"auto": False}}
        self.offline = {}      # name: seconds since 1970 it was last seen
        j = lambda f: os.path.join(self.tmp, f)  # noqa: E731
        for what in (mock.patch.multiple(recovery, STATE=self.tmp, STATE_DIR=self.tmp, UPDATE_GATE_JSON=j("gate.json"),
                                         UPDATE_ROUND_JSON=rec.round_path(self.tmp), PEERS_JSON=j("peers.json"),
                                         WAITING_TOLD_JSON=j("told.json"), boot_time=lambda: 0, boxes=lambda cfg: dict(BOXES),
                                         me=lambda cfg: self.me, quiet_peers=lambda cfg, now=None: set(),
                                         event=lambda *a, **k: None, ask=self.ask, tailscale_peers=self.tailscale,
                                         alert=lambda cfg, kind, *a, **k: self.alerts.append((kind, k.get("aid"))) or []),
                     mock.patch.object(recovery.time, "time", lambda: self.now),
                     mock.patch.object(recovery.time, "sleep", self.sleep)):
            what.start()
            self.addCleanup(what.stop)

    def sleep(self, s):
        self.now += s

    def ask(self, cfg, peer, op, args=None, timeout=20):
        got = self.peers[peer](self.now - T0)
        return {"ok": False, "error": "it doesn't answer"} if got is None else \
            {"ok": True, "auto": True, "follow": "releases", **got}

    def tailscale(self, bx):
        out = {n: {"online": n not in self.offline, "last_seen": self.offline.get(n, 0)} for n in bx}
        return {**out, "_self": {"online": True}}

    def gate(self, target=NEW):
        """(exit code, minutes it took)."""
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as cm:
            recovery.cmd_update_gate({}, type("A", (), {"target": target})())
        return cm.exception.code or 0, (self.now - T0) // MIN

    @staticmethod
    def updates(start, took, **after):
        """A machine that starts installing at minute `start` and is done `took` minutes later."""
        def at(t):
            if t < start * MIN:
                return {"update": {"checked": T0 - 86400}}
            if t < (start + took) * MIN:
                return {"update": {"state": "running", "target": NEW[:12], "started": T0 + start * MIN}}
            return {"update": {"state": "done", "commit": NEW[:12], "finished": T0 + (start + took) * MIN, **after}}
        return at

    def test_goes_after_the_machines_before_it_run_the_new_version_well(self):
        self.peers["birchbox"], self.peers["elmbox"] = self.updates(3, 8), self.updates(25, 8)
        rc, took = self.gate()
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(took, 25 + 8 + 10)

    def test_silence_in_the_middle_of_an_update_means_wait_then_not_tonight(self):
        """The answers come from the first machine's dashboard, which restarts during a switch, and stays down when
        the new version is bad."""
        good = self.updates(2, 8)
        self.peers["birchbox"] = lambda t: good(t) if t < 4 * MIN else None
        rc, took = self.gate()
        self.assertEqual((rc, took >= 120), (rec.REFUSE, True))
        self.assertIn("birchbox", rec.read_waits(self.tmp, now=self.now)["update"]["why"])

    def test_a_dashboard_that_restarts_and_answers_again_only_delays(self):
        good = self.updates(2, 8)
        self.peers["birchbox"] = lambda t: None if 5 * MIN <= t < 9 * MIN else good(t)
        self.assertEqual(self.gate()[0], 0)

    def test_dropping_off_tailscale_after_the_update_means_not_tonight(self):
        good = self.updates(2, 4)

        def peer(t):
            if t >= 7 * MIN:
                self.offline["birchbox"] = T0 + 7 * MIN
            return good(t)
        self.peers["birchbox"] = peer
        self.assertEqual(self.gate()[0], rec.REFUSE)

    def test_a_machine_that_died_updating_holds_the_others_until_it_answers_or_a_newer_release(self):
        good = self.updates(2, 8)

        def dies(t):
            if t < 4 * MIN:
                return good(t)
            self.offline["birchbox"] = T0 + 4 * MIN
        self.peers["birchbox"] = dies
        for night in range(5):
            self.now = T0 + night * 86400
            self.assertEqual(self.gate()[0], rec.REFUSE, night)
        self.now = T0 + 5 * 86400                       # marked as under maintenance
        with mock.patch.object(recovery, "quiet_peers", lambda cfg, now=None: {"birchbox"}):
            self.assertEqual(self.gate()[0], 0)
        self.now = T0
        self.offline.clear()
        self.assertEqual(self.gate()[0], rec.REFUSE)
        self.now = T0 + 6 * 86400                       # a newer release: it has been off since before that one
        self.assertEqual(self.gate("c" * 40)[0], 0)

    def test_it_answers_again_and_the_others_go_on(self):
        self.peers["birchbox"] = lambda t: None
        self.assertEqual(self.gate()[0], rec.REFUSE)
        self.now = T0 + 86400
        self.peers["birchbox"] = lambda t: {"update": {"state": "done", "commit": NEW[:12], "finished": T0 + 80000}}
        self.assertEqual(self.gate()[0], 0)

    def test_missing_from_its_own_list_is_noted(self):
        self.me = "elsewhere"
        self.assertEqual(self.gate()[0], rec.REFUSE)
        self.assertIn("list", rec.read_waits(self.tmp, now=self.now)["update"]["why"])

    def test_already_silent_when_the_wait_starts(self):
        """The first machine may have started before this one asked at all: only one that was off long before is
        skipped."""
        self.peers["birchbox"] = lambda t: None                   # on the tailnet, no answer
        self.assertEqual(self.gate()[0], rec.REFUSE)
        for ago, want in ((20 * MIN, rec.REFUSE), (9 * 3600, 0), (0, 0)):
            self.now = T0
            shutil.rmtree(os.path.join(self.tmp, "recovery"), True)
            self.offline = {"birchbox": T0 - ago}
            if not ago:
                self.offline, self.peers["birchbox"] = {}, lambda t: {"auto": False}
            self.assertEqual(self.gate()[0], want, ago)

    def test_an_update_that_takes_over_an_hour_still_counts_as_running(self):
        self.peers["birchbox"] = self.updates(0, 90)
        rc, took = self.gate()
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(took, 100)

    def test_undone_or_not_started_anywhere_before_stops_this_one(self):
        for bad in ({"broke": NEW[:12]}, {"state": "rolled_back", "target": NEW[:12]},
                    {"state": "done", "commit": NEW[:12], "finished": T0 - 86400, "start_failed": NEW[:7]}):
            self.now = T0
            self.peers["birchbox"] = lambda t, bad=bad: {"update": bad}
            self.assertEqual(self.gate(), (rec.REFUSE, 0))
        self.assertEqual(self.alerts, [])               # noted; the main machine tells the owner

    def test_every_machine_has_the_same_order(self):
        self.assertEqual(recovery.update_order(BOXES), recovery.update_order(dict(reversed(list(BOXES.items())))))
        self.peers["oakbox"] = self.updates(0, 1000)
        self.me = "birchbox"
        self.assertEqual(self.gate(), (0, 0))          # first by name, although BOXES names oakbox first

    def test_a_bug_in_the_gate_means_not_tonight(self):
        with mock.patch.object(recovery, "tailscale_peers", side_effect=KeyError("bug")):
            self.assertEqual(self.gate()[0], rec.REFUSE)

    # ---------- the updater with that gate ----------

    def update(self, switch_rc=0, last=None, locked=NEW, new_packages=100, was=OLD, before=None, busy=lambda: [],
               running=None, killed=False, keep=False):
        """sharedbox-update --auto on this machine: (exit code, commands run, update.json)."""
        flake, ran = os.path.join(self.tmp, "flake"), []
        os.makedirs(flake, exist_ok=True)
        lock = os.path.join(flake, "flake.lock")

        def write_lock(rev, day):
            sb.write_json(lock, {"nodes": {"treehouse": {"locked": {"rev": rev}}, "nixpkgs": {"locked": {
                "repo": "nixpkgs", "owner": "NixOS", "lastModified": day}}}})
        self.runs = running or was
        if not keep:            # keep: the next night, with what the last one left
            write_lock(was, 100)
            sb.write_json(os.path.join(self.tmp, "update.json"), before or {})

        def run(cmd, **kw):
            name, rc = os.path.basename(cmd[0]), 0
            ran.append(name)
            if name == "sharedbox-recovery":
                rc = self.gate()[0]
            elif name == "nix":
                self.assertIn(f"github:mh-anwar/treehouse/{NEW}", cmd)      # the commit, never a tag that could move
                write_lock(locked, new_packages)
            elif name == "treehouse-switch" and cmd[1] == "build":
                ran[-1] = "build"
            elif name == "treehouse-switch":
                self.assertIn("--automatic", cmd)
                rc = switch_rc
                self.runs = self.runs if rc else NEW
                sb.write_json(os.path.join(self.tmp, "last.json"), {"started": int(self.now) + 1, **(last or {})})
            return subprocess.CompletedProcess(cmd, rc, "", "")
        open(os.path.join(self.tmp, "sharedbox-recovery"), "w").close()
        with mock.patch.multiple(upd, STATUS=os.path.join(self.tmp, "update.json"), NIXOS_FLAKE=flake, nixos=lambda: True,
                                 SWITCH_LAST=os.path.join(self.tmp, "last.json"), under_maintenance=lambda: False,
                                 remote_release_tags=lambda *a: ({"nixos-v3.0.0": OLD, "nixos-v3.0.1": NEW}, {})), \
                mock.patch.object(upd.subprocess, "run", run), mock.patch.object(sb, "LIB_DIR", self.tmp), \
                mock.patch.object(sb, "STATE_DIR", self.tmp), \
                mock.patch.object(sb, "load_config", lambda *a, **k: {"AUTO_UPDATE": "1"}), \
                mock.patch.object(sb, "log_event", lambda *a, **k: None), \
                mock.patch.object(sbbusy, "reasons", lambda cfg, uids=None: busy()), \
                mock.patch.object(upd, "running_commit", lambda: self.runs[:7]), \
                mock.patch.object(sbdistro, "nixos_start_failed", lambda *a: ""), \
                mock.patch.object(sys, "argv", ["sharedbox-update", "--auto"]), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                upd.main()
                rc = 0
            except SystemExit as e:
                rc = e.code
            except KeyboardInterrupt:       # killed: nothing after it runs
                rc = "killed"
        self.rev = sb.read_json(lock)["nodes"]["treehouse"]["locked"]["rev"]
        return rc, ran, sb.read_json(os.path.join(self.tmp, "update.json"))

    def test_a_machine_that_vanishes_mid_switch_keeps_the_next_one_from_installing(self):
        good = self.updates(1, 8)
        self.peers["birchbox"] = lambda t: good(t) if t < 3 * MIN else None
        self.assertEqual(self.update()[:2], (0, ["sharedbox-recovery"]))
        self.now, self.peers["birchbox"] = T0, good
        rc, ran, st = self.update()
        self.assertEqual((rc, ran, st["state"]), (0, ["sharedbox-recovery", "nix", "build", "treehouse-switch"], "done"))

    def test_containers_a_wrong_commit_and_older_packages_install_nothing(self):
        rc, _, st = self.update(switch_rc=3)
        self.assertEqual((rc, self.rev, st["state"]), (0, OLD, "done"))
        self.assertIn("containers", rec.read_waits(self.tmp)["update"]["why"])
        rc, ran, st = self.update(locked="c" * 40)
        self.assertEqual((rc, self.rev, "treehouse-switch" in ran), (1, OLD, False))
        rc, ran, st = self.update(new_packages=90)
        self.assertEqual((rc, self.rev, "treehouse-switch" in ran), (1, OLD, False))

    def test_an_install_never_disturbs_anybodys_work(self):
        """Agents, or work of another machine here, all night: the next night, and the machines after it go on."""
        for night in range(3):
            self.now = T0 + night * 86400
            rc, ran, st = self.update(busy=lambda: ["ada: claude running node", "elmbox runs nix-daemon here"])
            self.assertEqual((rc, self.rev, "treehouse-switch" in ran), (0, OLD, False))
        verdict = rec.update_verdict({"update": st}, NEW, self.now, self.now - 1800)
        self.assertEqual(verdict[0], "go")
        title, text = rec.waiting_message({"oakbox": rec.read_waits(self.tmp, now=self.now)})
        self.assertIn("oakbox couldn't install the newest version for 3 nights: agents worked all night (ada: claude "
                      "running node, elmbox runs nix-daemon here)", text)
        # they finish after ten minutes; one quiet look between two steps isn't enough
        self.now, end = T0 + 4 * 86400, T0 + 4 * 86400 + 600
        looks = []
        rc, ran, st = self.update(busy=lambda: looks.append(self.now) or (["x"] if self.now < end and len(looks) != 3 else []))
        self.assertEqual((rc, ran[-1], st["state"]), (0, "treehouse-switch", "done"))
        self.assertGreaterEqual(self.now, end)
        self.assertEqual(rec.read_waits(self.tmp, now=self.now), {})

    def test_an_update_cut_off_before_its_switch_is_done_the_next_night(self):
        def power_cut():
            raise KeyboardInterrupt
        self.assertEqual(self.update(busy=power_cut)[0], "killed")
        self.assertEqual((self.rev, self.runs), (NEW, OLD))              # what it leaves behind
        self.now += 86400
        rc, ran, st = self.update(keep=True, running=OLD)
        self.assertEqual((rc, ran[-1], st["commit_full"], self.runs), (0, "treehouse-switch", NEW, NEW))
        self.assertEqual(os.listdir(os.path.join(self.tmp, "flake")), ["flake.lock"])
        # the lock alone names the new version, with nothing left that says why
        rc, ran, st = self.update(was=NEW, running=OLD)
        self.assertEqual((ran[-1], self.runs), ("treehouse-switch", NEW))
        # cut off right after the switch: it runs, and stays
        with open(os.path.join(self.tmp, "flake", "flake.lock.before-update"), "w") as f:
            f.write("{}")
        rc, ran, st = self.update(keep=True, running=NEW)
        self.assertEqual((ran, self.rev, st["state"]), ([], NEW, "done"))

    def test_two_updates_never_run_at_once(self):
        second = []

        def press_the_button():
            if not second:
                second.append(None)
                second[0] = self.update(keep=True)[1]
            return []
        self.assertIn("treehouse-switch", self.update(busy=press_the_button)[1])
        self.assertEqual((second[0], self.rev), ([], NEW))

    def test_the_first_machine_is_remembered_until_this_one_has_installed(self):
        """The first has the update and runs well, this one is busy; then the first dies."""
        self.peers["birchbox"] = lambda t: {"update": {"state": "done", "commit": NEW[:12], "finished": T0 - 7200}}
        self.assertIn("treehouse-switch", [*self.update()[1]])
        self.assertFalse(os.path.exists(rec.round_path(self.tmp)))       # installed: forgotten
        self.assertNotIn("treehouse-switch", self.update(busy=lambda: ["ada: claude"])[1])
        self.offline["birchbox"], self.now = T0 + 5000, T0 + 86400
        self.assertEqual(self.update()[1], ["sharedbox-recovery"])

    def test_put_right_by_hand_lets_the_others_go_on(self):
        st = self.update(was=NEW, before={"state": "rolled_back", "target": NEW[:12], "broke": NEW[:12]})[2]
        self.assertEqual(rec.update_broke({"update": st}, NEW), "")

    def test_an_internet_outage_is_not_the_versions_fault(self):
        for outage, broke in ((True, None), (False, NEW[:12])):
            _, _, st = self.update(switch_rc=1, last={"state": "rolled-back", "outage": outage})
            self.assertEqual((st.get("broke"), self.rev), (broke, OLD))


class FailedStart(unittest.TestCase):
    """The new kernel doesn't start: boot counting brings the old version back, and the profile still names the new."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sbstart-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        j = lambda *p: os.path.join(self.tmp, *p)  # noqa: E731
        for name, kernel, commit in (("old", "k1", OLD), ("new", "k2", NEW)):
            os.makedirs(j(name, "etc", "treehouse"))
            for part in ("kernel", "initrd", "kernel-modules"):
                os.symlink(j(kernel), j(name, part))
            with open(j(name, "etc", "treehouse", "version"), "w") as f:
                f.write(commit[:7] + "\n")
        for k in ("k1", "k2"):
            open(j(k), "w").close()
        os.symlink(j("old"), j("booted"))
        os.symlink(j("new"), j("profile"))
        self.set_profile_time(1000)
        self.boot, self.ran = 500, []        # started before the new version was installed
        real = {n: getattr(sbdistro, n) for n in ("nixos_reboot_required", "nixos_start_failed", "nixos_commit")}
        for what in (mock.patch.multiple(sbdistro, NIXOS_PROFILE=j("profile"),
                                         nixos_reboot_required=lambda *a: real["nixos_reboot_required"](j("booted"), j("profile")),
                                         nixos_start_failed=lambda *a: real["nixos_start_failed"](j("booted"), j("profile"), self.boot),
                                         nixos_commit=lambda *a: real["nixos_commit"](j("profile"))),
                     mock.patch.multiple(jan, REBOOT_WAIT_MAX=0, own_maintenance=lambda: False, run_gate=self.run_gate,
                                         GATE_QUICK_S=1e9),
                     mock.patch.object(sbbusy, "account", lambda uid: "ada"),
                     mock.patch.object(sb, "agent_processes", lambda uids: {}),    # not whoever runs this test
                     mock.patch.multiple(recovery, STATE=self.tmp, STATE_DIR=self.tmp, PEERS_JSON=j("peers.json"),
                                         MAINT_PEERS_JSON=j("m.json"), WAITING_TOLD_JSON=j("told.json"),
                                         boxes=lambda cfg: dict(BOXES), me=lambda cfg: "oakbox",
                                         quiet_peers=lambda cfg, now=None: set(), boot_time=lambda: self.boot,
                                         announce=lambda *a: T0, event=lambda *a, **k: None, ask=self.ask,
                                         main_machine=lambda cfg: "oakbox", reboot_base=lambda cfg, now: 0,
                                         tailscale_peers=lambda bx: {n: {"online": True} for n in bx},
                                         alert=lambda cfg, kind, title, text, **k: self.told.append((title, text))),
                     mock.patch("sbpower.boot_time", lambda: self.boot),
                     mock.patch.object(sb, "busiest_program", lambda pid: "node"),
                     mock.patch.object(recovery.sb, "LIB_DIR", os.path.join(LIB)),
                     mock.patch.object(sb, "STATE_DIR", self.tmp), mock.patch.object(sb, "REBOOT_STATE", j("reboot.json")),
                     mock.patch.object(sb, "limited_accounts", lambda cfg: {"ada": (1000, None)}),
                     mock.patch.object(sb, "busy_agents", lambda uids, seconds=0: {9: (1000, "claude")} if self.busy() else {}),
                     mock.patch.object(sb, "pkg_busy", lambda: False), mock.patch.object(sb, "log_event", lambda *a, **k: None),
                     mock.patch.object(jan.time, "sleep", self.sleep), mock.patch.object(jan.time, "time", lambda: self.clock),
                     mock.patch.object(jan.subprocess, "run", self.run_cmd)):
            what.start()
            self.addCleanup(what.stop)
        self.clock, self.busy, self.told, self.peer, self.updating = T0, lambda: False, [], lambda t: {}, "inactive"

    def set_profile_time(self, t):
        os.utime(os.path.join(self.tmp, "profile"), (t, t), follow_symlinks=False)

    def sleep(self, s):
        self.clock += s

    def ask(self, cfg, peer, op, args=None, timeout=20):
        got = self.peer(self.clock - T0)
        return {"ok": False} if got is None else {"ok": True, "update": got}

    def run_gate(self, cmd):
        """The real restart gate, as the janitor calls it."""
        a = type("A", (), {"why": "updates", "delay_min": 5, "no_wait": False, "phase": cmd[-1]})()
        with mock.patch.object(recovery, "run", lambda cmd, t=0: (3, self.updating + "\n", "")), contextlib.redirect_stderr(io.StringIO()):
            try:
                recovery.cmd_restart_gate({"RECOVERY": "on"}, a)
            except SystemExit as e:
                return e.code or 0

    def run_cmd(self, cmd, **kw):
        self.ran.append(tuple(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def night(self, if_required=True):
        """One night's restart: did the machine restart?"""
        self.ran.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                jan.cmd_reboot(dict(sb.DEFAULTS), type("A", (), {"dry_run": False, "if_required": if_required})())
            except SystemExit:
                pass
        did = [c[1] for c in self.ran if c[0] == "/sbin/shutdown"]
        return did == ["-r"]

    def days(self, n, each):
        """N days: each(day) at night, and the main machine's daily look at noon."""
        out = []
        for day in range(n):
            self.clock = T0 - T0 % 86400 + day * 86400 + 9 * 3600       # night here, whatever the time zone
            each(day)
            self.told.clear()
            with mock.patch.object(recovery.time, "localtime", lambda t=0: type("T", (), {"tm_hour": 12})()):
                recovery.tell_waiting({}, self.clock + 10 * 3600)
            out += [(day, *t) for t in self.told]
        return out

    def test_one_try_then_no_more_restarts(self):
        self.assertTrue(self.night())                  # the new version is waiting: restart into it
        self.boot = 2000                               # it didn't start; this is the old version again

        def each(day):
            self.assertFalse(self.night())
            jan.note_failed_start()
        said = self.days(8, each)
        self.assertEqual([d for d, *_ in said], [2])
        self.assertIn(NEW[:7], said[0][2])
        self.set_profile_time(3000)                    # the next release
        self.assertTrue(self.night())
        jan.note_failed_start()
        self.assertNotIn("start", rec.read_waits(self.tmp, now=self.clock))

    def test_the_other_machines_dont_restart_into_it(self):
        self.peer = lambda t: {"start_failed": NEW[:7]}
        for if_required in (True, False):
            self.assertFalse(self.night(if_required))

    def test_a_failure_during_the_wait_is_seen(self):
        """The machine before restarts first: this one asks again after waiting for it, not only before."""
        waited = lambda name, states, now, s: ("wait", "elmbox is restarting") if now < T0 + 1200 else ("go", "")  # noqa: E731
        for after, restarts in (({"start_failed": NEW[:7]}, False), ({}, True)):
            self.clock = T0
            self.peer = lambda t, after=after: after if t >= 600 else {}
            with mock.patch.object(rec, "restart_verdict", waited):
                self.assertEqual(self.night(), restarts)

    def test_a_machine_that_restarted_and_doesnt_answer(self):
        sb.write_json(os.path.join(self.tmp, "peers.json"), {"elmbox": {"ts": T0 - 600, "back_ts": T0 - 60}})
        self.peer = lambda t: None
        self.assertFalse(self.night())

    def test_agents_are_never_interrupted_and_the_owner_hears_weekly(self):
        """60 nights, a new version every second day: the nights still add up."""
        self.busy = lambda: True

        def each(day):
            if day % 2:
                self.set_profile_time(1000 + day)
                with open(os.path.join(self.tmp, "new", "etc", "treehouse", "version"), "w") as f:
                    f.write(f"{day:07d}")
            self.assertFalse(self.night(if_required=False))     # the planned restart of the same night
            self.assertFalse(self.night())
        said = self.days(60, each)
        self.assertEqual([d for d, *_ in said], list(range(2, 60, 7)))
        self.assertIn("oakbox couldn't restart for 3 nights", said[0][2])
        self.assertIn("ada: claude running node", said[0][2])

    def test_planned_restarts_count_without_an_update(self):
        self.busy = lambda: True
        os.unlink(os.path.join(self.tmp, "profile"))
        os.symlink(os.path.join(self.tmp, "old"), os.path.join(self.tmp, "profile"))
        self.assertEqual([d for d, *_ in self.days(4, lambda day: self.night(if_required=False))], [2])

    def test_a_restart_ends_the_count(self):
        self.busy = lambda: True
        self.days(2, lambda day: self.night())
        self.boot = self.clock + 3600
        self.clock += 7200
        self.assertEqual(rec.read_waits(self.tmp, self.boot, self.clock), {})

    def test_work_that_starts_during_the_warning_calls_it_off_before_it_is_named(self):
        for after in (60, 230):                         # also close to the end
            self.clock = T0
            self.busy = lambda after=after: self.clock > T0 + after
            with mock.patch.object(sb, "busiest_program", lambda pid: self.ran.append(("named",)) or "node"):
                self.assertFalse(self.night())
            did = [c[1] if c[0] == "/sbin/shutdown" else c[0] for c in self.ran]
            self.assertLess(did.index("-c"), did.index("named"))
            self.assertLess(self.clock, T0 + 300)

    def test_restart_retries_after_a_gap_between_turns(self):
        self.busy = lambda: T0 + 10 < self.clock < T0 + 90
        with mock.patch.object(jan, "REBOOT_WAIT_MAX", 600), mock.patch.object(jan, "run_gate", wraps=self.run_gate) as gate:
            self.night()
        self.assertEqual([c[1] for c in self.ran if c[0] == "/sbin/shutdown"], ["-r", "-c", "-r"])
        self.assertEqual([call.args[0][-1] for call in gate.call_args_list],
                         ["wait", "announce", "withdraw", "wait", "announce"])
        self.assertEqual(sb.read_json(sb.REBOOT_STATE)["since"], T0)

    def test_repeated_interruptions_keep_the_original_deadline(self):
        self.busy = lambda: T0 + 10 < self.clock < T0 + 60 or self.clock > T0 + 150
        with mock.patch.object(jan, "REBOOT_WAIT_MAX", 300):
            self.night()
        self.assertEqual([c[1] for c in self.ran if c[0] == "/sbin/shutdown"], ["-r", "-c", "-r", "-c"])
        self.assertLess(self.clock, T0 + 321)
        self.assertFalse(os.path.exists(sb.REBOOT_STATE))

    def test_failed_cancel_preserves_restart_announcement(self):
        self.busy = lambda: self.clock > T0 + 10
        def run(cmd, **kw):
            return subprocess.CompletedProcess(cmd, int("-c" in cmd))
        with mock.patch.object(jan, "REBOOT_WAIT_MAX", 600), mock.patch.object(jan, "run_gate", wraps=self.run_gate) as gate, \
                mock.patch.object(jan.subprocess, "run", run):
            self.night()
        self.assertEqual([call.args[0][-1] for call in gate.call_args_list], ["wait", "announce"])
        self.assertEqual(sb.read_json(sb.REBOOT_STATE)["state"], "rebooting")

    def test_no_restart_while_an_update_runs(self):
        for state, restarts in (("activating", False), ("inactive", True)):
            self.clock, self.updating = T0, state
            self.assertEqual(self.night(), restarts)


class OneMessage(unittest.TestCase):
    def test_every_machine_in_one_message_and_the_same_reason_once(self):
        w = lambda n, why: {"nights": n, "why": why, "fix": "Do this."}  # noqa: E731
        title, text = rec.waiting_message({"oakbox": {"update": w(4, "birchbox: it doesn't answer")},
                                           "elmbox": {"update": w(3, "birchbox: it doesn't answer"), "restart": w(2, "x")},
                                           "birchbox": {"restart": w(9, "agents worked all night (ada: codex)")}})
        self.assertEqual(title, "birchbox, elmbox, oakbox: an update or restart is waiting")
        self.assertEqual(text.count("doesn't answer"), 1)
        self.assertIn("elmbox and oakbox couldn't install the newest version for 4 nights", text)
        self.assertIsNone(rec.waiting_message({"oakbox": {"restart": w(2, "x")}, "elmbox": {}}))

    def test_no_main_machine_known(self):
        """The first by name that is online sends it, and nobody else."""
        with tempfile.TemporaryDirectory() as d:
            rec.save_waits(d, {"update": {"since": T0, "last": T0, "nights": 5, "night": "x", "why": "w", "fix": "f"}})
            for me, up, sends in (("birchbox", BOXES, True), ("oakbox", BOXES, False), ("elmbox", ("elmbox", "oakbox"), True)):
                told = []
                with mock.patch.multiple(
                        recovery, WAITING_TOLD_JSON=os.path.join(d, me), STATE_DIR=d, boxes=lambda cfg: dict(BOXES),
                        me=lambda cfg, me=me: me, main_machine=lambda cfg: "", ask=lambda *a, **k: {}, boot_time=lambda: 0,
                        tailscale_peers=lambda bx, up=up: {n: {"online": n in up} for n in bx},
                        alert=lambda *a, **k: told.append(a)), \
                        mock.patch.object(recovery.time, "localtime", lambda t=0: type("T", (), {"tm_hour": 12})()):
                    recovery.tell_waiting({}, T0 + 60)
                self.assertEqual(bool(told), sends, me)

    def test_only_the_main_machine_sends_it(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.multiple(
                recovery, WAITING_TOLD_JSON=os.path.join(d, "t"), boxes=lambda cfg: dict(BOXES), me=lambda cfg: "oakbox",
                main_machine=lambda cfg: "birchbox", tailscale_peers=lambda bx: {}, ask=mock.Mock(side_effect=AssertionError)), \
                mock.patch.object(recovery.time, "localtime", lambda t=0: type("T", (), {"tm_hour": 12})()):
            recovery.tell_waiting({}, T0)


class Busy(unittest.TestCase):
    """What counts as work an install or a restart would disturb."""
    SS = ("0 0 100.64.0.3:22 100.64.0.2:51000 users:((\"sshd-session\",pid=11,fd=7),(\"sshd-session\",pid=10,fd=7))\n"
          "\t bbr rto:203 bytes_sent:%d bytes_acked:5 bytes_received:100 segs_out:3\n"
          "0 0 [::ffff:100.64.0.3]:%d [::ffff:100.64.0.4]:52000 users:((\"chrome\",pid=30,fd=9))\n"
          "\t cubic bytes_sent:%d bytes_received:7\n"
          "0 0 192.0.2.1:443 192.0.2.9:4000\n\t cubic bytes_sent:%d\n")

    def machines(self, before, after, procs, port=9222):
        looks = iter([before, after])
        with mock.patch.object(sbbusy, "ss", lambda: sbbusy.connections(self.SS % ((n := next(looks))[0], port, *n[1:]))), \
                mock.patch.object(sb, "boxes", lambda cfg: dict(BOXES)), \
                mock.patch.object(sb, "tailscale_ip4", lambda: BOXES["oakbox"]), \
                mock.patch.object(sb, "process_table", lambda: procs), mock.patch.object(sbbusy.time, "sleep", lambda s: None):
            return sbbusy.machines({"WEB_PORT": "8090"})

    def test_work_of_linked_machines(self):
        kept = {10: (1, "sshd-session", 0), 11: (10, "sshd-session", 0), 30: (1, "chrome", 9)}
        check = {**kept, 12: (11, "bash", 0), 13: (12, "pytest", 5)}
        quiet, moved = (0, 0, 0), (0, 90_000, 0)
        self.assertEqual(self.machines(quiet, quiet, kept), [])                       # a kept connection
        self.assertEqual(self.machines(quiet, quiet, check), ["birchbox runs pytest here"])
        self.assertEqual(self.machines(quiet, (90_000, 0, 0), kept), ["birchbox moves data with an SSH tunnel or file copy here"])
        window = {**kept, 12: (11, "bash", 0)}
        for argv, says in ((["-bash"], []), (["bash", "-c", "read x"], ["birchbox runs bash here"])):   # only a prompt, or a command
            with mock.patch.object(sb, "argv_of", lambda p, argv=argv: argv):
                self.assertEqual(self.machines(quiet, quiet, window), says)
        with mock.patch.object(sb, "argv_of", lambda p: ["-bash"]):         # a window that runs something
            self.assertEqual(self.machines(quiet, quiet, {**window, 13: (12, "vim", 0)}), ["birchbox runs vim here"])
        self.assertEqual(self.machines(quiet, moved, kept), ["elmbox moves data with chrome here"])    # its browser here
        self.assertEqual(self.machines(quiet, moved, kept, port=8090), [])            # the dashboard, asked by the others
        self.assertEqual(self.machines(quiet, (0, 0, 90_000), kept), [])              # not a linked machine

    # What idle and waiting agents look like, recorded from running ones: pid: (parent, name, session, seconds after the
    # agent, command line).
    CODEX = "/opt/sharedbox/agents/openai+codex/bin/"
    T3_CLAUDE = {20: (1, "claude.exe", 20, 0, ["claude", "--output-format", "stream-json"]),
                 21: (20, "sh", 20, 0, ["/bin/sh", "-c", "read -r _ <&4 || exit 1", "t3-claude"])}     # T3's own helper
    CLAUDE = {20: (1, "claude.exe", 9, 0, ["claude"]), 21: (20, "python3", 9, 0, ["python3", "mcp.py"]),
              22: (20, "bash", 9, 0, ["bash", "-c", "python3 mcp.py; true"]), 23: (22, "python3", 9, 0, ["python3", "mcp.py"])}
    CODEX_IDLE = {20: (1, "codex", 9, 0, [CODEX + "codex"]), 21: (20, "python3", 9, 1, ["python3", "mcp.py"]),
                  22: (20, "bash", 9, 1, ["bash", "-c", "python3 mcp.py; true"]), 23: (22, "python3", 9, 1, ["python3", "mcp.py"]),
                  24: (20, "codex-code-mode", 9, 500, [CODEX + "codex-code-mode-host", "--listen", "stdio://"])}

    def waiting(self, tree, found=None):
        import sbagents
        table = {p: (v[0], v[1], 0) for p, v in tree.items()}
        agents = {p: (1000, a, 0) for p, v in tree.items() for a in [sbagents.which(v[1], v[4])] if a}
        with mock.patch.object(sb, "busy_agents", lambda uids, seconds=0: {}), \
                mock.patch.object(sbbusy, "account", lambda uid: "ada"), \
                mock.patch.object(sb, "argv_of", lambda p: tree[p][4]), \
                mock.patch.object(sb, "session_age", lambda p: (tree[p][2], 7200 - tree[p][3])), \
                mock.patch.object(sb, "process_table", lambda: table), \
                mock.patch.object(sb, "agent_processes", lambda uids: agents):
            return sbbusy.agents({1000}, found)

    def test_an_idle_agent_and_what_it_keeps_running(self):
        for tree in (self.T3_CLAUDE, self.CLAUDE, self.CODEX_IDLE):
            self.assertEqual(self.waiting(tree), [])

    def test_an_agent_that_waits_quietly(self):
        """Nothing uses the processor: only what is below the agent tells it apart from an idle one."""
        called = []
        shell = {30: (20, "bash", 30, 2, ["bash", "-c", "source snapshot; sleep 600"]), 31: (30, "sleep", 30, 2, ["sleep", "600"])}
        alone = {30: (20, "sleep", 30, 5, ["sleep", "600"])}           # `bash -lc "sleep 600"` became the sleep
        late = {30: (20, "make", 9, 300, ["make"])}                    # an agent that keeps commands in its own session
        for idle, more, want in ((self.T3_CLAUDE, shell, "claude (process 20, started 2 h ago) waiting for sleep"),
                                 (self.CLAUDE, shell, "claude (process 20, started 2 h ago) waiting for sleep"),
                                 (self.CODEX_IDLE, alone, "codex (process 20, started 2 h ago) waiting for sleep"),
                                 (self.CLAUDE, late, "claude (process 20, started 2 h ago) waiting for make")):
            self.assertEqual(self.waiting({**idle, **more}, lambda: called.append(1)), ["ada: " + want])
        self.assertEqual(len(called), 4)        # the restart is called off for these too

    def test_an_agent_that_waits_for_another_machine(self):
        ssh = {30: (20, "bash", 30, 2, ["bash", "-c", "source snapshot"]),
               31: (30, "ssh", 30, 2, ["ssh", "-o", "BatchMode=yes", "ada@birchbox", "cd app && sudo pytest --key s3cret"])}
        self.assertEqual(self.waiting({**self.T3_CLAUDE, **ssh}),
                         ["ada: claude (process 20, started 2 h ago) waiting for pytest on birchbox"])
        for argv, says in ((["ssh", "-p22", "-N", "birchbox"], "a command on birchbox"), (["ssh"], "a command on another machine"),
                           (["ssh", "birchbox", "TOKEN=abc", "timeout", "60", "/usr/bin/make", "all"], "make on birchbox"),
                           (["ssh", "birchbox", "$(odd)"], "a command on birchbox"),
                           (["ssh", "birchbox", "for i in 1 2; do make; done"], "a command on birchbox")):
            self.assertEqual(sbbusy.remote_command(argv), says)

    def test_t3_answers_for_its_account_and_no_answer_counts_as_busy(self):
        me = os.getuid()
        for rc, out, want in ((0, "[]", 0), (0, '["a subagent is running"]', 1), (1, "", 1), (0, "junk", 1)):
            with mock.patch.object(sbbusy.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, rc, out, "")):
                self.assertEqual(len(sbbusy.t3({me})), want)

    def test_box_busy(self):
        box = sbtestenv.load_box()
        import sbboxt3tick
        with mock.patch.object(sbboxt3tick, "t3_db_work", return_value=(["a subagent is running", "an agent is waiting for an answer",
                                                                        "a scheduled task is due"], 0, 0)) as work, \
                mock.patch.object(sbboxt3tick, "t3_proc_work", lambda: ["a program is running in a T3 terminal"]), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            sbboxt3tick.cmd_busy(None)
            work.assert_called_once_with(first_busy=True)
        self.assertEqual(out.getvalue().strip(), '["a subagent is running"]')
        self.assertTrue(box)


class Switch(unittest.TestCase):
    """treehouse-switch's own checks."""

    def test_an_automatic_switch_refuses_to_stop_containers(self):
        text = ("would stop the following units: polkit.service, docker.service\n"
                "would NOT restart the following changed units: containerd.service\nwould start the following units: podman.service\n")
        self.assertEqual(switch.would_stop_containers(text), ["docker.service"])
        self.assertEqual(switch.would_stop_containers("would NOT restart the following changed units: docker.service"), [])
        out = lambda rc, t: (lambda *a, **k: subprocess.CompletedProcess(a, rc, t, ""))  # noqa: E731
        for n, rc, t, risky in ((3, 0, text, True), (0, 0, text, False), (3, 0, "would start: x", False), (3, 1, "", True)):
            with mock.patch.multiple(switch, containers=lambda n=n: n, run=out(rc, t), restarts_user_docker=lambda new: False):
                self.assertEqual(bool(switch.container_risk("/nix/store/x")), risky)

    def test_an_accounts_own_docker_counts_too(self):
        d = tempfile.mkdtemp(prefix="sbswitch-")
        self.addCleanup(shutil.rmtree, d, True)
        for name, text in (("a", "x=1\n"), ("b", "x=2\n"), ("c", "x=2\nX-RestartIfChanged=false\n")):
            os.makedirs(os.path.join(d, name, os.path.dirname(switch.USER_DOCKER)))
            with open(os.path.join(d, name, switch.USER_DOCKER), "w") as f:
                f.write(text)
        risk = lambda new: switch.restarts_user_docker(os.path.join(d, new), os.path.join(d, "a"))  # noqa: E731
        self.assertEqual([risk("a"), risk("b"), risk("c")], [False, True, False])

    def apply(self, tailscale, dashboard=lambda s, t: False):
        """One switch where Tailscale's state is tailscale(system running now)."""
        d = tempfile.mkdtemp(prefix="sbswitch-")
        self.addCleanup(shutil.rmtree, d, True)
        clock, running = [T0], ["old"]
        with mock.patch.multiple(switch, LAST=os.path.join(d, "last"), FAILED=os.path.join(d, "failed"),
                                 CONFIRM=os.path.join(d, "c", "confirm"), ssh_ok=lambda: True, firewall_ok=lambda: True,
                                 dashboard_ok=lambda: dashboard(running[0], clock[0] - T0),
                                 treehouse_ok=lambda: True, gateway_ok=lambda: True, log=lambda m: None,
                                 tailscale_online=lambda: tailscale(running[0], clock[0] - T0),
                                 activate=lambda s: running.__setitem__(0, s) or 0), \
                mock.patch.object(switch.time, "time", lambda: clock[0]), \
                mock.patch.object(switch.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)):
            switch.apply("new", "old", 300, False)
            return running[0], switch.read_json(switch.FAILED, {}), switch.read_json(switch.LAST, {}).get("outage", False)

    def test_dashboard_must_still_answer_after_a_switch(self):
        def online(s, t):
            return True

        self.assertEqual(self.apply(online, lambda s, t: s == "old")[0], "old")
        self.assertEqual(self.apply(online, lambda s, t: s == "old" or t > 20)[0], "new")
        self.assertEqual(self.apply(online, lambda s, t: s == "old" or t % 15 != 10)[0], "old")
        self.assertEqual(self.apply(online, lambda s, t: False)[0], "new")

    def test_dashboard_probe_is_bounded_and_needs_an_explicit_answer(self):
        for result, expected in [(subprocess.TimeoutExpired("probe", 6), False),
                                 (subprocess.CompletedProcess([], 0, b""), False),
                                 (subprocess.CompletedProcess([], 0, b"ok\n"), True)]:
            with mock.patch.object(switch, "run", side_effect=[result]) as run:
                self.assertEqual(switch.dashboard_ok(), expected)
                self.assertEqual(run.call_args.kwargs["timeout"], 6)

    def test_a_version_that_breaks_only_tailscale_is_undone(self):
        self.assertEqual(self.apply(lambda s, t: True)[0], "new")
        self.assertEqual(self.apply(lambda s, t: False)[0], "new")                # it wasn't online before either
        self.assertEqual(self.apply(lambda s, t: t == 0 or t > 60)[0], "new")     # it needs a minute to reconnect
        running, failed, outage = self.apply(lambda s, t: s == "old")
        self.assertEqual((running, list(failed), outage), ("old", ["new"], False))
        running, failed, outage = self.apply(lambda s, t: t < 6)                 # offline on the old one as well
        self.assertEqual((running, failed, outage), ("old", {}, True))

    def confirm_on(self, polls, timeout=300):
        """`confirm --on oakbox` against a machine that answers polls in turn: None (unreachable) or (system, state, started).
        Returns (exit code, how often it was confirmed, every ssh command, what it said)."""
        clock, sent, cmds, said = [T0], [], [], []
        polls = list(polls)

        def run(cmd, **kw):
            cmds.append(cmd)
            if cmd[-1].endswith("confirm"):
                sent.append(clock[0])
                return subprocess.CompletedProcess(cmd, 0)
            now = polls.pop(0) if len(polls) > 1 else polls[0]
            if now is None:
                return subprocess.CompletedProcess(cmd, 255, "")
            system, state, started = now
            return subprocess.CompletedProcess(cmd, 0, f"{system}\n" + json.dumps({"state": state, "new": "new", "started": started}))
        with mock.patch.multiple(switch, run=run, log=said.append), mock.patch.object(switch.time, "time", lambda: clock[0]), \
                mock.patch.object(switch.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)):
            return switch.confirm_on("oakbox", timeout), len(sent), cmds, said

    def test_a_confirmation_survives_a_connection_that_breaks(self):
        before, during, after = ("old", "done", 1), ("old", "switching", 2), ("new", "switching", 2)
        rc, sent, cmds, _ = self.confirm_on([before, None, during, None, None, after, ("new", "done", 2)])
        self.assertEqual((rc, sent), (0, 1))                                   # not while the old version still ran
        self.assertTrue(all("ControlPath=none" in c for c in cmds))            # never a connection somebody else may end

    def test_a_confirmation_says_when_the_version_did_not_stay(self):
        self.assertEqual(self.confirm_on([("new", "switching", 2), ("old", "rolling-back", 2), ("old", "rolled-back", 2)])[0], 1)
        rc, sent, _, said = self.confirm_on([("old", "done", 1)], timeout=60)  # no switch ever began
        self.assertEqual((rc, sent), (1, 0))
        self.assertIn("gave up", said[-1])
        self.assertEqual(self.confirm_on([None], timeout=60)[:2], (1, 0))

    def test_nothing_to_confirm_is_said(self):
        d = tempfile.mkdtemp(prefix="sbswitch-")
        self.addCleanup(shutil.rmtree, d, True)
        said, mark = [], os.path.join(d, "c", "confirm")
        with mock.patch.multiple(switch, LAST=os.path.join(d, "last"), CONFIRM=mark, log=said.append), \
                mock.patch.object(sys, "argv", ["treehouse-switch", "confirm"]):
            self.assertEqual((switch.main(), os.path.exists(mark)), (1, False))
            switch.write_json(switch.LAST, {"state": "switching"})
            self.assertEqual((switch.main(), os.path.exists(mark)), (0, True))


if __name__ == "__main__":
    unittest.main()
