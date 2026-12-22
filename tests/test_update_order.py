"""Nightly updates across linked machines, with the real gate (sharedbox-recovery update-gate), the real updater
(sharedbox-update --auto) and the real restart (sharedbox-janitor reboot): one machine at a time, a machine that stops
answering, a version that doesn't start. Only the network, the clock and the commands are made up.
    python3 -m unittest tests.test_update_order -v"""
import contextlib
import importlib.machinery
import importlib.util
import io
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
        for what in (mock.patch.multiple(recovery, STATE=self.tmp, UPDATE_GATE_JSON=j("gate.json"),
                                         UPDATE_HELD_JSON=j("held.json"), boxes=lambda cfg: dict(BOXES),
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

    def gate(self):
        """(exit code, minutes it took)."""
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as cm:
            recovery.cmd_update_gate({}, type("A", (), {"target": NEW})())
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
        self.assertEqual([k for k, _ in self.alerts], ["update-waiting"])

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

    def test_already_silent_when_the_wait_starts(self):
        """The first machine may have started before this one asked at all: only one that was off long before is
        skipped."""
        self.peers["birchbox"] = lambda t: None                   # on the tailnet, no answer
        self.assertEqual(self.gate()[0], rec.REFUSE)
        for ago, want in ((20 * MIN, rec.REFUSE), (9 * 3600, 0), (0, 0)):
            self.now = T0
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
        self.assertEqual({k for k, _ in self.alerts}, {"update-held"})

    def test_every_machine_has_the_same_order(self):
        self.assertEqual(recovery.update_order(BOXES), recovery.update_order(dict(reversed(list(BOXES.items())))))
        self.peers["oakbox"] = self.updates(0, 1000)
        self.me = "birchbox"
        self.assertEqual(self.gate(), (0, 0))          # first by name, although BOXES names oakbox first

    def test_a_bug_in_the_gate_means_not_tonight(self):
        with mock.patch.object(recovery, "tailscale_peers", side_effect=KeyError("bug")):
            self.assertEqual(self.gate()[0], rec.REFUSE)

    # ---------- the updater with that gate ----------

    def update(self, switch_rc=0, last=None, locked=NEW, new_packages=100):
        """sharedbox-update --auto on this machine: (exit code, commands run, update.json)."""
        flake, ran = os.path.join(self.tmp, "flake"), []
        os.makedirs(flake, exist_ok=True)
        lock = os.path.join(flake, "flake.lock")

        def write_lock(rev, day):
            sb.write_json(lock, {"nodes": {"treehouse": {"locked": {"rev": rev}}, "nixpkgs": {"locked": {
                "repo": "nixpkgs", "owner": "NixOS", "lastModified": day}}}})
        write_lock(OLD, 100)
        sb.write_json(os.path.join(self.tmp, "update.json"), {})

        def run(cmd, **kw):
            name, rc = os.path.basename(cmd[0]), 0
            ran.append(name)
            if name == "sharedbox-recovery":
                rc = self.gate()[0]
            elif name == "nix":
                self.assertIn(f"github:mh-anwar/treehouse/{NEW}", cmd)      # the commit, never a tag that could move
                write_lock(locked, new_packages)
            elif name == "treehouse-switch":
                self.assertIn("--automatic", cmd)
                rc = switch_rc
                sb.write_json(os.path.join(self.tmp, "last.json"), {"started": int(self.now) + 1, **(last or {})})
            return subprocess.CompletedProcess(cmd, rc, "", "")
        open(os.path.join(self.tmp, "sharedbox-recovery"), "w").close()
        with mock.patch.multiple(upd, STATUS=os.path.join(self.tmp, "update.json"), NIXOS_FLAKE=flake, nixos=lambda: True,
                                 SWITCH_LAST=os.path.join(self.tmp, "last.json"), under_maintenance=lambda: False,
                                 remote_release_tags=lambda *a: {"nixos-v3.0.0": OLD, "nixos-v3.0.1": NEW}), \
                mock.patch.object(upd.subprocess, "run", run), mock.patch.object(sb, "LIB_DIR", self.tmp), \
                mock.patch.object(sb, "load_config", lambda *a, **k: {"AUTO_UPDATE": "1"}), \
                mock.patch.object(sb, "log_event", lambda *a, **k: None), \
                mock.patch.object(sys, "argv", ["sharedbox-update", "--auto"]), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                upd.main()
                rc = 0
            except SystemExit as e:
                rc = e.code
        self.rev = sb.read_json(lock)["nodes"]["treehouse"]["locked"]["rev"]
        return rc, ran, sb.read_json(os.path.join(self.tmp, "update.json"))

    def test_a_machine_that_vanishes_mid_switch_keeps_the_next_one_from_installing(self):
        good = self.updates(1, 8)
        self.peers["birchbox"] = lambda t: good(t) if t < 3 * MIN else None
        self.assertEqual(self.update()[:2], (0, ["sharedbox-recovery"]))
        self.now, self.peers["birchbox"] = T0, good
        rc, ran, st = self.update()
        self.assertEqual((rc, ran, st["state"]), (0, ["sharedbox-recovery", "nix", "treehouse-switch"], "done"))

    def test_containers_a_wrong_commit_and_older_packages_install_nothing(self):
        rc, _, st = self.update(switch_rc=3)
        self.assertEqual((rc, self.rev, st["state"]), (0, OLD, "done"))
        self.assertIn("containers", st["held"])
        rc, ran, st = self.update(locked="c" * 40)
        self.assertEqual((rc, self.rev, "treehouse-switch" in ran), (1, OLD, False))
        rc, ran, st = self.update(new_packages=90)
        self.assertEqual((rc, self.rev, "treehouse-switch" in ran), (1, OLD, False))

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
                     mock.patch.multiple(jan, RESTART_MISSED=j("missed.json"), REBOOT_WAIT_MAX=0,
                                         recovery_cmd=self.recovery_cmd, own_maintenance=lambda: False,
                                         run_gate=lambda cmd: 0),
                     mock.patch.object(sb, "STATE_DIR", self.tmp), mock.patch.object(sb, "REBOOT_STATE", j("reboot.json")),
                     mock.patch.object(sb, "limited_accounts", lambda cfg: {"ada": (1000, None)}),
                     mock.patch.object(sb, "busy_agents", lambda uids, seconds=0: {9: (1000, "claude")} if self.busy() else {}),
                     mock.patch.object(sb, "pkg_busy", lambda: False), mock.patch.object(sb, "log_event", lambda *a, **k: None),
                     mock.patch.object(jan.time, "sleep", self.sleep), mock.patch.object(jan.time, "time", lambda: self.clock),
                     mock.patch.object(jan.subprocess, "run", self.run_cmd)):
            what.start()
            self.addCleanup(what.stop)
        self.clock, self.busy, self.start_gate = T0, lambda: False, 0

    def set_profile_time(self, t):
        os.utime(os.path.join(self.tmp, "profile"), (t, t), follow_symlinks=False)

    def sleep(self, s):
        self.clock += s

    def recovery_cmd(self, *args, **kw):
        self.ran.append(args)
        return self.start_gate if args[0] == "start-gate" else 0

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

    def told(self):
        return [c[c.index("--kind") + 1] for c in self.ran if c[0] == "tell-owner"]

    def test_one_try_then_no_more_restarts_and_one_message(self):
        self.assertTrue(self.night())                  # the new version is waiting: restart into it
        self.boot = 2000                               # it didn't start; this is the old version again
        self.assertFalse(self.night())
        for want in (["start-failed"], []):
            self.ran.clear()
            jan.note_failed_start()
            self.assertEqual(self.told(), want)
        self.assertEqual(sb.read_json(os.path.join(self.tmp, "update.json"))["start_failed"], NEW[:7])
        self.assertFalse(self.night())
        self.set_profile_time(3000)                    # the next release
        self.assertTrue(self.night())
        jan.note_failed_start()
        self.assertEqual(sb.read_json(os.path.join(self.tmp, "update.json"))["start_failed"], "")

    def test_the_other_machines_dont_restart_into_it(self):
        self.start_gate = rec.REFUSE
        for if_required in (True, False):
            self.assertFalse(self.night(if_required))
            self.assertIn(("start-gate", "--target", NEW[:7]), self.ran)

    def test_start_gate_asks_the_others(self):
        for failed, want in (("", 0), (NEW[:7], rec.REFUSE)):
            with mock.patch.multiple(recovery, boxes=lambda cfg: dict(BOXES), me=lambda cfg: "oakbox",
                                     tailscale_peers=lambda bx: {n: {"online": True} for n in bx},
                                     ask=lambda cfg, p, op, timeout=20: {"ok": True, "update": {"start_failed": failed}}), \
                    contextlib.redirect_stdout(io.StringIO()):
                try:
                    recovery.cmd_start_gate({}, type("A", (), {"target": NEW[:7]})())
                    rc = 0
                except SystemExit as e:
                    rc = e.code
            self.assertEqual(rc, want)

    def test_agents_are_never_interrupted_and_the_owner_is_asked_once(self):
        self.busy = lambda: True
        asked = []
        for day in range(6):
            self.clock = T0 + day * 86400
            self.assertFalse(self.night(if_required=False))     # the planned restart of the same night
            asked += self.told()
            self.assertFalse(self.night())
            asked += self.told()
            self.assertEqual(asked, [] if day < 2 else ["restart-waiting"], day)

    def test_an_agent_that_starts_during_the_warning_calls_it_off(self):
        self.busy = lambda: self.clock > T0 + 60
        self.assertFalse(self.night())
        self.assertIn("-c", [c[1] for c in self.ran if c[0] == "/sbin/shutdown"])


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

    def apply(self, tailscale):
        """One switch where Tailscale's state is tailscale(system running now)."""
        d = tempfile.mkdtemp(prefix="sbswitch-")
        self.addCleanup(shutil.rmtree, d, True)
        clock, running = [T0], ["old"]
        with mock.patch.multiple(switch, LAST=os.path.join(d, "last"), FAILED=os.path.join(d, "failed"),
                                 CONFIRM=os.path.join(d, "c", "confirm"), ssh_ok=lambda: True, firewall_ok=lambda: True,
                                 treehouse_ok=lambda: True, gateway_ok=lambda: True, log=lambda m: None,
                                 tailscale_online=lambda: tailscale(running[0], clock[0] - T0),
                                 activate=lambda s: running.__setitem__(0, s) or 0), \
                mock.patch.object(switch.time, "time", lambda: clock[0]), \
                mock.patch.object(switch.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)):
            switch.apply("new", "old", 300, False)
            return running[0], switch.read_json(switch.FAILED, {}), switch.read_json(switch.LAST, {}).get("outage", False)

    def test_a_version_that_breaks_only_tailscale_is_undone(self):
        self.assertEqual(self.apply(lambda s, t: True)[0], "new")
        self.assertEqual(self.apply(lambda s, t: False)[0], "new")                # it wasn't online before either
        self.assertEqual(self.apply(lambda s, t: t == 0 or t > 60)[0], "new")     # it needs a minute to reconnect
        running, failed, outage = self.apply(lambda s, t: s == "old")
        self.assertEqual((running, list(failed), outage), ("old", ["new"], False))
        running, failed, outage = self.apply(lambda s, t: t < 6)                 # offline on the old one as well
        self.assertEqual((running, failed, outage), ("old", {}, True))


if __name__ == "__main__":
    unittest.main()
