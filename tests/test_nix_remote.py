"""Nix builds on the machine with room (lib/sbnixremote.py): which derivations may move, where they go, who is
trusted, and the build hook's wire format. python3 -m unittest tests.test_nix_remote"""

import io
import os
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import sbtestenv  # noqa: F401,E402
import sbnixremote as nr  # noqa: E402
from test_federation import NOW, fake_key  # noqa: E402

FEATS = ["benchmark", "big-parallel", "kvm", "nixos-test"]


def drv(env="", out='("out","/nix/store/7-job","","")'):
    return f'Derive([{out}],[],[],"x86_64-linux","/bin/bash",["-c","x"],[{env}])'


def peer(name, ip, feats=FEATS, system="x86_64-linux"):
    return {"ip": ip, "key": nr.sbfed.key_id(fake_key(name)), "host_key": nr.sbfed.key_id(fake_key("h" + name)),
            "system": system, "features": feats, "localBuild": True}


PEERS = {"oakbox": peer("oakbox", "100.64.0.2"), "elmbox": peer("elmbox", "100.64.0.3"),
         "fir": peer("fir", "100.64.0.4")}


def place(n, here, rooms, job, system="x86_64-linux", feats=(), jobs=None, lost=(), peers=PEERS):
    """Where n builds started at once go."""
    jobs, out = [] if jobs is None else jobs, []
    for _ in range(n):
        m = nr.choose(job, here, rooms, peers, jobs, NOW, system, feats, lost)
        jobs.append({"m": m or here, "cores": job["cores"], "t": NOW})
        out.append(m or here)
    return out


class WhatMayMove(unittest.TestCase):
    def test_no_cycle_even_with_different_rosters_and_offline_peers(self):
        machines = dict(PEERS, birchbox=peer("birchbox", "100.64.0.1"))
        directions = set()
        for i in range(64):
            text = drv(out=f'("out","/nix/store/{i}-job","","")')
            # Each host sees a different subset. A local ranking must still exist with no cycle.
            edges = {n: set(nr.build_targets(text, n, {m: p for m, p in machines.items() if m != n}))
                     for n in machines}
            directions.update(n for n, m in (("birchbox", "oakbox"), ("oakbox", "birchbox")) if m in edges[n])
            for n, targets in edges.items():
                for m in targets:
                    self.assertNotIn(n, edges[m])
                    self.assertTrue(edges[m] < targets)
                    self.assertEqual(set(nr.build_targets(text, n, {m: machines[m]})), {m})
        self.assertEqual(directions, {"birchbox", "oakbox"})

    def test_old_receivers_and_unknown_outputs_stay_local(self):
        old = dict(PEERS["oakbox"])
        old.pop("localBuild")
        self.assertEqual(nr.build_targets(drv(), "birchbox", {"oakbox": old}), {})
        self.assertEqual(nr.build_targets(drv(out='("out","","","")'), "birchbox", PEERS), {})
        self.assertEqual(nr.build_targets("?", "birchbox", PEERS), {})

    def test_vm_tests_and_big_builds(self):
        self.assertEqual(nr.drv_job(drv(), ["kvm", "nixos-test"]), {"cores": 4, "small": False})
        self.assertEqual(nr.drv_job(drv(), ["big-parallel"]), {"cores": 8, "small": False})
        self.assertEqual(nr.drv_job(drv('("src","/nix/store/s")')), {"cores": 4, "small": False})

    def test_glue_is_small(self):
        self.assertTrue(nr.drv_job(drv('("buildCommand","ln -s a b")'))["small"])
        self.assertFalse(nr.drv_job(drv('("buildCommand","make"),("src","/nix/store/s")'))["small"])

    def test_builds_with_network_never_move(self):
        self.assertIsNone(nr.drv_job(drv(out='("out","/nix/store/x","sha256","abc")')))
        self.assertIsNone(nr.drv_job(drv(out='("lib","/nix/store/y","",""),("out","/nix/store/x","r:sha256","abc")')))
        self.assertIsNone(nr.drv_job(drv(out='("out","","r:sha256","")')))     # content-addressed
        self.assertIsNone(nr.drv_job(drv('("__noChroot","1")')))

    def test_unknown_format_stays(self):
        self.assertIsNone(nr.drv_job('DrvWithVersion("xp-dyn-drv",[("out","/x","","")])'))
        self.assertIsNone(nr.drv_job(""))


class Where(unittest.TestCase):
    VM = {"cores": 4, "small": False}

    def test_two_four_way_vm_test_runs_leave_the_small_machine(self):
        # the incident: two agents each start 4 VM tests on the 8-core machine while bigger ones are idle
        rooms = {"birchbox": 8.0, "oakbox": 24.0, "elmbox": 12.0, "fir": 8.0}
        got = place(8, "birchbox", rooms, self.VM, feats=["kvm", "nixos-test"])
        self.assertNotIn("birchbox", got[:5])
        self.assertLessEqual(got.count("birchbox"), 1)
        self.assertGreaterEqual(got.count("oakbox"), 4)
        self.assertGreaterEqual(got.count("elmbox"), 1)

    def test_the_big_machine_keeps_its_own_until_it_is_full(self):
        rooms = {"birchbox": 24.0, "oakbox": 12.0, "elmbox": 8.0, "fir": 8.0}
        got = place(8, "birchbox", rooms, self.VM)
        self.assertEqual(got[:3], ["birchbox"] * 3)
        self.assertIn("oakbox", got)

    def test_small_builds_stay_unless_there_is_no_room(self):
        small = {"cores": 1, "small": True}
        self.assertEqual(place(1, "birchbox", {"birchbox": 3.0, "oakbox": 24.0}, small), ["birchbox"])
        self.assertEqual(place(1, "birchbox", {"birchbox": 0.5, "oakbox": 24.0}, small), ["oakbox"])

    def test_needs_the_right_machine(self):
        rooms = {"birchbox": 1.0, "oakbox": 24.0}
        peers = {"oakbox": peer("oakbox", "100.64.0.2", feats=["benchmark"])}
        self.assertEqual(place(1, "birchbox", rooms, self.VM, feats=["kvm"], peers=peers), ["birchbox"])
        self.assertEqual(place(1, "birchbox", rooms, self.VM, system="aarch64-linux"), ["birchbox"])

    def test_silent_and_lost_machines_get_nothing(self):
        self.assertEqual(place(1, "birchbox", {"birchbox": 1.0}, self.VM), ["birchbox"])
        self.assertEqual(place(1, "birchbox", {"birchbox": 1.0, "oakbox": 24.0}, self.VM, lost={"oakbox"}), ["birchbox"])

    def test_only_small_builds_cross_wifi_when_this_machine_is_full(self):
        def go(mine, wifi=False, peers=None, small=False):
            return nr.choose(dict(self.VM, small=small), "birchbox", {"birchbox": mine, "oakbox": 24.0, "elmbox": 12.0}, peers or PEERS, [],
                             NOW, "x86_64-linux", (), (), wifi)
        self.assertEqual((go(4.0), go(4.0, wifi=True), go(0.5, wifi=True)), ("oakbox", None, None))
        self.assertEqual(go(0.5, wifi=True, small=True), "oakbox")
        air = dict(PEERS, oakbox=dict(PEERS["oakbox"], wifi=True))
        self.assertEqual((go(4.0, peers=air), go(0.5, peers=air)), ("elmbox", "elmbox"), "a wired one first")

    def test_tied_remote_builders_use_the_same_order_as_sessions(self):
        rooms = {"birchbox": 1.0, "oakbox": 16.0, "elmbox": 16.0}
        self.assertEqual(nr.choose(self.VM, "birchbox", rooms, PEERS, [], NOW, "x86_64-linux", ()), "elmbox")

    def test_on_wifi(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(d + "/net/wlan0/wireless")
            os.makedirs(d + "/net/eth0")
            for rows, want in (([("wlan0", 600)], True), ([("wlan0", 600), ("eth0", 100)], False), ([], False)):
                with open(d + "/route", "w") as f:
                    f.write("Iface\tDestination\n" + "".join(f"{n} 00000000 0100000A 0003 0 0 {m} 00000000\n" for n, m in rows))
                self.assertIs(nr.on_wifi(d + "/route", d + "/net"), want, rows)

    def test_store_cleanup_only_defers_builds_during_io_pressure_below_the_configured_floor(self):
        import sbcommon as sb
        busy = sb.PRESSURE["psi_io"][0] + 1
        # The store has 8 GiB free. The user disk has 80 GiB.
        def space(path="/home"):
            return 160 << 30, (8 if path == "/nix/store" else 80) << 30

        with mock.patch.object(sb, "disk_free", side_effect=space) as disk, mock.patch.object(nr, "read_json") as marker:
            for floor, pressure, expected in [
                (12 << 30, busy, True), (str(12 << 30), busy, True),
                (8 << 30, busy, False), (0, busy, False), (None, busy, False),
                (12 << 30, busy - 1, False), (12 << 30, None, False),
            ]:
                marker.return_value = {"minFree": floor}
                self.assertIs(nr.defer_remote_build(pressure), expected, (floor, pressure))
            disk.side_effect = OSError
            self.assertFalse(nr.defer_remote_build(busy))

    def test_a_hand_out_fades_as_the_load_shows_it(self):
        jobs = [{"m": "oakbox", "cores": 8, "t": NOW}]
        self.assertAlmostEqual(nr.reserved(jobs, "oakbox", NOW), 8)
        self.assertLess(nr.reserved(jobs, "oakbox", NOW + 180), 0.5)

    def test_jobs_file(self):
        with tempfile.TemporaryDirectory() as d:
            j = nr.Jobs(os.path.join(d, "run", "jobs.json"))
            j.update(lambda st: st["jobs"].append({"m": "oakbox", "cores": 4, "t": time.time()}))
            j.update(lambda st: st["lost"].__setitem__("fir", time.time() - 2 * nr.LOST_S))
            self.assertEqual(j.update(lambda st: (len(st["jobs"]), st["lost"])), (1, {}))


class Trust(unittest.TestCase):
    BOXES = {"birchbox": "100.64.0.1", "oakbox": "100.64.0.2", "elmbox": "100.64.0.3"}

    def doc(self, name, ts=NOW, **nix):
        o = dict({"key": fake_key(name), "system": "x86_64-linux", "features": FEATS}, **nix)
        return nr.sbfed.build_roster(name, "secondary", {}, 1, ts, host_key=fake_key("h" + name), nix=o)

    def test_keys_only_from_their_machine_and_restricted(self):
        docs = {"oakbox": self.doc("oakbox"), "elmbox": self.doc("elmbox", ts=NOW - 30 * 86400), "gone": self.doc("gone")}
        peers = nr.peers_from(self.BOXES, "birchbox", docs, NOW)
        self.assertEqual(list(peers), ["oakbox"])          # not a stale one, not one that left BOXES
        self.assertEqual(nr.authorized_keys(peers),
                         f'from="100.64.0.2",restrict {nr.sbfed.key_id(fake_key("oakbox"))} oakbox\n')

    def test_only_upgraded_receivers_advertise_local_builds(self):
        for value in (True, False, "true", 1, None):
            docs = {"oakbox": self.doc("oakbox", localBuild=value)}
            peers = nr.peers_from(self.BOXES, "birchbox", docs, NOW)
            self.assertEqual(bool(nr.build_targets(drv(), "birchbox", peers)), value is True)

    def test_a_roster_cannot_smuggle_options(self):
        docs = {"oakbox": self.doc("oakbox", key='command="sh" ' + fake_key("oakbox"))}
        self.assertEqual(nr.peers_from(self.BOXES, "birchbox", docs, NOW), {})
        o = nr.clean_offer({"key": fake_key("a"), "system": "x86_64-linux", "features": ["kvm", "x y", 3, "a,b"]})
        self.assertEqual(o["features"], ["kvm"])
        self.assertNotIn("wifi", o)
        self.assertIs(nr.clean_offer({"key": fake_key("a"), "system": "x86_64-linux", "wifi": True})["wifi"], True)
        self.assertIsNone(nr.clean_offer({"key": fake_key("a"), "system": "x86 -"}))

    def test_written_once(self):
        with tempfile.TemporaryDirectory() as d:
            peers = nr.peers_from(self.BOXES, "birchbox", {"oakbox": self.doc("oakbox")}, NOW)
            self.assertTrue(nr.apply_peers("birchbox", peers, d))
            self.assertFalse(nr.apply_peers("birchbox", peers, d))
            self.assertTrue(nr.apply_peers("birchbox", {}, d))
            self.assertEqual(os.path.getsize(os.path.join(d, "authorized_keys")), 0)


FAKE_NIX = r'''#!/usr/bin/env python3
# stands in for `nix __build-remote`: reads the same messages, logs the machine, and does what MODE says
import os, sys
sys.path.insert(0, os.environ["LIB"])
import sbnixremote as nr
w = nr.Wire(lambda n: os.read(0, n))
conf = {}
while w.num():
    k = w.string(); conf[k] = w.string()
w.string(); w.num(); w.string(); w.string(); w.strings()
uri = conf["builders"].split()[0]
def say(s): os.write(2, (s + "\n").encode())
if "100.64.0.4" in uri:
    say("cannot build on " + uri); say("# decline"); sys.exit(0)
say("# accept"); say(uri)
inputs, wanted = w.strings(), w.strings()
say(f"got {inputs} {wanted}")
mode = os.environ["MODE"]
if mode == "fail":
    say(f"build of '/nix/store/x.drv' on '{uri}' failed: exit 1"); sys.exit(1)
if mode == "dies" and "100.64.0.2" in uri:
    say("connection reset"); sys.exit(1)
say("done")
'''


class Hook(unittest.TestCase):
    """The real hook against a stand-in for Nix's own, speaking the daemon's side of the protocol."""

    def run_hook(self, mode="ok", builders=nr.BUILDERS, rooms=None, text=None):
        rooms = rooms or {"birchbox": 1, "oakbox": 24, "elmbox": 12}
        with tempfile.TemporaryDirectory() as d:
            nr.sbfed.write_private(f"{d}/peers.json", '{"me": "birchbox", "peers": ' + __import__("json").dumps(PEERS) + "}")
            for name, body in (("nix", FAKE_NIX), ("x.drv", text or drv('("src","s")'))):
                with open(f"{d}/{name}", "w") as f:
                    f.write(body)
            os.chmod(f"{d}/nix", 0o755)
            run = (f"import os, sys, runpy; [os.dup2(os.open(os.devnull, os.O_RDWR), n) for n in (4, 5)]; sys.path.insert(0, {os.path.join(ROOT, 'lib')!r}); import sbnixremote as nr;"
                   f"nr.DIR = {d!r}; J = nr.Jobs; nr.Jobs = lambda: J({d + '/jobs.json'!r});"
                   f"sys.argv = ['hook', {d + '/nix'!r}, '__build-remote', '3'];"
                   f"g = runpy.run_path({os.path.join(ROOT, 'lib', 'sharedbox-nix-hook')!r}, run_name='hook');"
                   f"R = g['main'].__globals__['Rooms'];"
                   f"R.__init__ = lambda s, me, peers: setattr(s, 'wifi', False); R.here = lambda s: {rooms['birchbox']};"
                   f"R.all = lambda s: {rooms!r}; sys.exit(g['main']())")
            msg = (nr.num(1) + nr.string("cores") + nr.string("0") + nr.num(1) + nr.string("builders")
                   + nr.string(builders) + nr.num(0) + nr.string("try") + nr.num(1) + nr.string("x86_64-linux")
                   + nr.string(f"{d}/x.drv") + nr.num(1) + nr.string("kvm")
                   + nr.num(2) + nr.string("/nix/store/a") + nr.string("/nix/store/b") + nr.num(1) + nr.string("out"))
            r = subprocess.run([sys.executable, "-c", run], input=msg, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               timeout=60, env=dict(os.environ, MODE=mode, LIB=os.path.join(ROOT, "lib")))
            return r.returncode, r.stdout.decode()

    def test_live_link_and_disk_conditions_on_switch_and_retry(self):
        import sbmulti
        rooms_type = runpy.run_path(os.path.join(ROOT, "lib", "sharedbox-nix-hook"))["Rooms"]
        peers = {"oakbox": dict(PEERS["oakbox"], wifi=True)}
        rooms = rooms_type("birchbox", peers)
        fresh = {"kind": "wired", "at": time.time(), "mbps": 1000}
        remote = {"ncpu": 20, "link": fresh}
        with mock.patch.object(sbmulti, "local_link", return_value=fresh), mock.patch.object(rooms, "here", return_value=1), \
                mock.patch.object(sbmulti, "fetch_box", return_value=(remote, "")):
            def choose():
                rooms.asked = 0
                return nr.choose({"small": False}, "birchbox", rooms.all(), peers, [], NOW, "x86_64-linux", (), wifi=rooms.wifi)
            self.assertEqual(choose(), "oakbox")
            remote["link"] = {"kind": "wifi", "at": time.time()}
            self.assertIsNone(choose())
            remote.update(link=fresh, reply_ms=300)
            self.assertIsNone(choose())
            remote["reply_ms"] = 20
            for disk in ({"disk_free": 9.6}, {"disk_free_b": 2 << 30}, {"disk_free": 28.0, "nix_defer": True}):
                remote.update(disk)
                self.assertIsNone(choose(), disk)
                for key in disk:
                    remote.pop(key)
            remote.update(disk_free=None, nix_defer=1)
            self.assertEqual(choose(), "oakbox")  # only a boolean true pauses incoming builds
            remote.update(disk_free=28.0, nix_defer=False)
            self.assertEqual(choose(), "oakbox")

    def test_hands_the_build_over(self):
        rc, out = self.run_hook()
        self.assertEqual(rc, 0, out)
        lines = out.splitlines()
        self.assertEqual(lines[:2], ["# accept", "ssh-ng://treehouse-nix@100.64.0.2"])
        self.assertIn("got ['/nix/store/a', '/nix/store/b'] ['out']", lines)

    def test_stays_when_there_is_room_here_or_it_fetches(self):
        self.assertEqual(self.run_hook(rooms={"birchbox": 24, "oakbox": 12})[1], "# decline\n")
        self.assertEqual(self.run_hook(text=drv(out='("out","/x","sha256","a")'))[1], "# decline\n")
        self.assertEqual(self.run_hook(builders="")[1], "# decline-permanently\n")

    def test_ineligible_idle_machine_cannot_take_or_retry_the_build(self):
        # For 2-job oak is below birch and elm above it. Oak cannot take even an orphan.
        text = drv(out='("out","/nix/store/2-job","","")')
        self.assertEqual(self.run_hook(text=text, rooms={"birchbox": 1, "oakbox": 30})[1], "# decline\n")
        # For 13-job oak can accept but elm is below birch, even after oak dies.
        rc, out = self.run_hook("dies", text=drv(out='("out","/nix/store/13-job","","")'))
        self.assertEqual(rc, 1, out)
        self.assertNotIn("again on", out)

    def test_a_machine_that_refuses_is_skipped(self):
        rc, out = self.run_hook(rooms={"birchbox": 1, "fir": 30, "elmbox": 12})
        self.assertEqual(rc, 0, out)
        self.assertIn("treehouse-nix@100.64.0.3", out)
        self.assertEqual(out.count("# "), 1, out)          # the daemon hears one answer

    def test_a_failed_build_is_not_repeated(self):
        rc, out = self.run_hook("fail")
        self.assertEqual((rc, out.count("got [")), (1, 1), out)

    def test_a_lost_machine_is_replaced(self):
        rc, out = self.run_hook("dies")
        self.assertEqual(rc, 0, out)
        self.assertIn("lost oakbox", out)
        self.assertIn("again on elmbox", out)
        self.assertEqual((out.count("# accept"), out.count("got [")), (1, 2), out)

    def test_nobody_left(self):
        rc, out = self.run_hook("dies", rooms={"birchbox": 1, "oakbox": 24})
        self.assertEqual(rc, 1)
        self.assertIn("run the command again", out)


class WireFormat(unittest.TestCase):
    def test_round_trip(self):
        data = nr.num(3) + nr.string("abc") + nr.string("12345678") + nr.num(2) + nr.string("") + nr.string("é")
        w = nr.Wire(io.BytesIO(data).read)
        self.assertEqual((w.num(), w.string(), w.string(), w.strings()), (3, "abc", "12345678", ["", "é"]))
        self.assertEqual(w.take(), data)
        self.assertRaises(EOFError, w.num)


if __name__ == "__main__":
    unittest.main()
