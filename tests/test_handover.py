"""Moving the main role between machines (`box machines main NAME`, sharedbox-admin fed-handover; lib/sbfed.py):
the package, re-homing on the other machines, two main machines followed by nobody, the public site guard, and a
whole hand-over between two faked machines with real ssh-keygen signatures.
    python3 -m unittest tests.test_handover -v"""

import contextlib
import importlib.machinery
import io
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import sbtestenv  # noqa: E402,F401  (first: throwaway conf/state for the run)
import sbcloudflare  # noqa: E402
import sbcommon as sb  # noqa: E402
import sbfed as f  # noqa: E402
import sbpower  # noqa: E402
import sbshared  # noqa: E402
import sbwebcore  # noqa: E402
import sbwebmachines  # noqa: E402

NOW = 1_800_000_000


def load(name, rel):
    loader = importlib.machinery.SourceFileLoader(name, os.path.join(ROOT, "lib", rel))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


adm = sbtestenv.load_admin()
REAL_LOAD = sb.load_config


def u(uid, status="active", home=None):
    d = {"uid": uid, "status": status, "keys": [], "limits": {}}
    if home:
        d["home"] = home
    return d


def roster(box, role, users=None, ts=NOW, handover=None, public=False):
    return f.build_roster(box, role, users or {}, 5, ts, handover=handover, public=public)


HID = "0123456789abcdef0123456789abcdef"


class Primaries(unittest.TestCase):
    def test_one_main_machine(self):
        docs = {"birchbox": roster("birchbox", "primary"), "oakbox": roster("oakbox", "secondary")}
        self.assertEqual(f.primaries(docs, NOW), ["birchbox"])

    def test_two_main_machines_are_both_reported(self):
        docs = {"birchbox": roster("birchbox", "primary"), "oakbox": roster("oakbox", "primary")}
        self.assertEqual(f.primaries(docs, NOW), ["birchbox", "oakbox"])

    def test_a_claim_taken_over_while_that_machine_is_off_no_longer_counts(self):
        # the old main machine was turned off right after the hand-over: its last roster still says primary
        old = roster("birchbox", "primary", ts=NOW - 2000)
        new = roster("oakbox", "primary", ts=NOW, handover={"from": "birchbox", "at": NOW - 1990, "id": HID})
        self.assertEqual(f.primaries({"birchbox": old, "oakbox": new}, NOW), ["oakbox"])

    def test_a_claim_is_not_believed_while_that_machine_keeps_publishing(self):
        # a linked machine says it took over, but birchbox is on and still says it is the main machine
        old = roster("birchbox", "primary", ts=NOW - 60)
        rogue = roster("elmbox", "primary", handover={"from": "birchbox", "at": NOW, "id": HID})
        self.assertEqual(f.primaries({"birchbox": old, "elmbox": rogue}, NOW), ["birchbox", "elmbox"])

    def test_a_take_over_time_in_the_future_is_refused(self):
        old = roster("birchbox", "primary", ts=NOW - 5000)
        rogue = roster("elmbox", "primary", handover={"from": "birchbox", "at": NOW + 10 ** 9, "id": HID})
        self.assertEqual(f.primaries({"birchbox": old, "elmbox": rogue}, NOW), ["birchbox", "elmbox"])

    def test_clocks_apart(self):
        # oakbox's clock is 30 s behind birchbox's: the take-over time is the package's (birchbox's clock), so
        # birchbox's last roster from just before the hand-over is still older than it
        old = roster("birchbox", "primary", ts=NOW - 1000)
        new = roster("oakbox", "primary", ts=NOW - 30, handover={"from": "birchbox", "at": NOW - 999, "id": HID})
        self.assertEqual(f.primaries({"birchbox": old, "oakbox": new}, NOW), ["oakbox"])

    def test_stale_rosters_dont_count(self):
        docs = {"birchbox": roster("birchbox", "primary", ts=NOW - 3 * 86400)}
        self.assertEqual(f.primaries(docs, NOW), [])


class Rehome(unittest.TestCase):
    """A third machine's copies follow the main role to its new machine instead of reporting conflicts, but only
    on the old main machine's own word."""

    local = {"dave": {"uid": 2000, "status": "active", "home_box": "birchbox"}}
    new = roster("oakbox", "primary", {"dave": u(2000, home="oakbox")},
                 handover={"from": "birchbox", "at": NOW, "id": HID})
    old = roster("birchbox", "secondary", handover={"to": "oakbox", "at": NOW, "id": HID})

    def plan(self, up, peers=None, local=None):
        return f.plan_accounts(up, local or self.local, {"dave": 2000}, 2000, 2999, peers)

    def test_old_main_machine_says_it_handed_over(self):
        self.assertEqual(self.plan(self.new, {"birchbox": self.old}), [("rehome", "dave", "birchbox")])

    def test_the_new_main_machines_word_alone_is_not_enough(self):
        self.assertEqual(self.plan(self.new)[0][0], "conflict")
        self.assertEqual(self.plan(self.new, {"birchbox": roster("birchbox", "primary")})[0][0], "conflict")
        # nor when the ids of the two sides differ
        other = roster("birchbox", "secondary", handover={"to": "oakbox", "at": NOW, "id": "f" * 32})
        self.assertEqual(self.plan(self.new, {"birchbox": other})[0][0], "conflict")

    def test_rehome_then_follows_the_new_main_machine(self):
        up = roster("oakbox", "primary", {"dave": u(2000, "suspended", home="oakbox")},
                    handover={"from": "birchbox", "at": NOW, "id": HID})
        self.assertEqual([a for a, _, _ in self.plan(up, {"birchbox": self.old})], ["rehome", "suspend"])

    def test_a_local_account_is_never_taken_over(self):
        local = {"dave": {"uid": 2000, "status": "active"}}
        self.assertEqual(self.plan(self.new, {"birchbox": self.old}, local)[0][0], "conflict")

    def test_a_secondary_saying_it_handed_over_doesnt_make_the_new_one_primary(self):
        up = roster("oakbox", "secondary", {"dave": u(2000, home="oakbox")})
        self.assertFalse(f.handed_over("birchbox", up, self.old))


class Follow(unittest.TestCase):
    """fed-sync's step 3: a secondary follows the one main machine; with two it goes on following the one it knows, or
    neither when it knows none, and says so."""

    def follow(self, role, docs):
        applied = []
        st = {"applied": {}, "log": []}
        with mock.patch.object(adm, "fed_apply_accounts", lambda cfg, st, doc, peers=None: applied.append(doc["box"])):
            adm.fed_follow({}, st, role, docs, NOW)
            adm.fed_follow({}, st, role, docs, NOW)  # logged once, not every run
        return applied, st

    def test_one_main_machine_is_followed(self):
        applied, st = self.follow("secondary", {"birchbox": roster("birchbox", "primary"),
                                                "oakbox": roster("oakbox", "secondary")})
        self.assertEqual((applied, st["applied"].get("mains", ""), st["log"]), (["birchbox", "birchbox"], "", []))

    def test_two_main_machines_are_followed_by_nobody(self):
        applied, st = self.follow("secondary", {"birchbox": roster("birchbox", "primary"),
                                                "oakbox": roster("oakbox", "primary")})
        self.assertEqual(applied, [])
        self.assertIn("birchbox and oakbox all say they are the main machine", st["applied"]["mains"])
        self.assertEqual(len(st["log"]), 1)

    def test_a_main_machine_seeing_another_says_so(self):
        applied, st = self.follow("primary", {"oakbox": roster("oakbox", "primary")})
        self.assertEqual(applied, [])
        self.assertIn("this machine and oakbox all say", st["applied"]["mains"])


class Package(unittest.TestCase):
    def test_roster_fields(self):
        d = roster("oakbox", "primary", handover={"from": "birchbox", "at": NOW, "id": HID}, public="tun1")
        self.assertEqual(d["handover"], {"from": "birchbox", "at": NOW, "id": HID})
        self.assertEqual(d["public"], "tun1")
        self.assertNotIn("handover", roster("oakbox", "primary", handover={"from": "x", "at": NOW, "id": "short"}))
        self.assertNotIn("public", roster("oakbox", "primary"))

    def test_rosters_show_only_a_hash_of_the_secret_id(self):
        hs = {"to": "oakbox", "at": NOW, "hid": HID, "done": NOW}
        h = adm.roster_handover(hs)
        self.assertEqual(h["id"], f.public_id(HID))
        self.assertNotEqual(h["id"], HID)
        # while it runs: "handing over", so no machine reads this one as the main machine still
        self.assertEqual(adm.roster_handover(dict(hs, pending=True)),
                         {"to": "oakbox", "at": NOW, "id": f.public_id(HID), "pending": True})
        self.assertIsNone(adm.roster_handover({"from": "x", "hid": HID, "at": NOW, "state": "taking"}))
        # dropped (the new machine failed, or never got it): "to" stays, but it never happened
        self.assertIsNone(adm.roster_handover({"to": "oakbox", "at": NOW, "hid": HID, "dropped": NOW}))

    def test_public_sites(self):
        docs = {"oakbox": roster("oakbox", "primary", ts=NOW, public="tun1"),
                "elmbox": roster("elmbox", "secondary", ts=NOW, public="tun2"),
                "ashbox": roster("ashbox", "secondary", ts=NOW - 3600, public="tun1"),   # an hour old: not now
                "yewbox": roster("yewbox", "secondary", ts=NOW, public=True)}            # older version: any tunnel
        self.assertEqual(f.public_sites(docs, NOW, "birchbox", "tun1"), ["oakbox", "yewbox"])

    def test_check_handover(self):
        doc = f.build_handover("birchbox", "oakbox", {"dave": {"uid": 2000}}, {}, {}, {}, NOW, HID)
        self.assertEqual(f.check_handover(doc, "birchbox", "oakbox", NOW + 5, HID), (True, ""))
        self.assertFalse(f.check_handover(doc, "birchbox", "elmbox", NOW, HID)[0])         # someone else's
        self.assertFalse(f.check_handover(doc, "elmbox", "oakbox", NOW, HID)[0])           # from someone else
        self.assertFalse(f.check_handover(doc, "birchbox", "oakbox", NOW, "f" * 32)[0])    # another hand-over
        self.assertFalse(f.check_handover(doc, "birchbox", "oakbox", NOW + 3600, HID)[0])  # too old
        self.assertFalse(f.check_handover(roster("birchbox", "primary"), "birchbox", "oakbox", NOW, HID)[0])

    def test_merge(self):
        users = {"dave": {"uid": 2000, "status": "active", "email": "dave@example.net"},
                 "kai": {"uid": 2001, "status": "suspended"},
                 "lee": {"uid": 2002, "status": "active", "home_box": "elmbox"}}   # birchbox only holds a copy
        local = {"dave": {"uid": 2000, "status": "active", "home_box": "birchbox"},
                 "zed": {"uid": 2005, "status": "suspended", "home_box": "birchbox"},
                 "lee": {"uid": 2002, "status": "active", "home_box": "elmbox"}}
        recs, taken, skipped, problems = f.merge_handover(users, local, {"dave": 2000, "zed": 2005, "lee": 2002},
                                                          2000, 2999, "birchbox")
        self.assertEqual((taken, skipped, problems), (["dave"], ["kai", "lee"], []))
        self.assertEqual(recs["dave"], {"uid": 2000, "status": "active", "email": "dave@example.net"})
        self.assertEqual(recs["zed"], local["zed"])  # records only this machine has stay as they are
        self.assertEqual(recs["lee"], local["lee"])

    def test_merge_refuses(self):
        users = {"dave": {"uid": 2000, "status": "active"}}
        m = lambda local, passwd: f.merge_handover(users, local, passwd, 2000, 2999, "birchbox")[3]  # noqa: E731
        self.assertIn("no account here", m({}, {})[0])
        self.assertIn("uid 2002 here", m({"dave": {"home_box": "birchbox"}}, {"dave": 2002})[0])
        self.assertIn("isn't a copy", m({}, {"dave": 2000})[0])
        self.assertIn("not a friend", f.merge_handover({"root": {"uid": 0}}, {}, {}, 2000, 2999, "birchbox")[3][0])
        # the copy here comes from another machine than the sender: its record (email) is not replaced
        self.assertIn("not a copy from birchbox", m({"dave": {"home_box": "elmbox"}}, {"dave": 2000})[0])
        self.assertIn("not a copy from birchbox", m({"dave": {}}, {"dave": 2000})[0])


class TunnelGuard(unittest.TestCase):
    def test_live_elsewhere(self):
        self.assertEqual(sbcloudflare.live_elsewhere(True, ["oakbox"], [{"origin_ips": ["198.51.100.1"]}]), "")
        self.assertIn("oakbox runs", sbcloudflare.live_elsewhere(False, ["oakbox"], None))
        why = sbcloudflare.live_elsewhere(False, [], [{"origin_ips": ["198.51.100.1"]}])
        self.assertIn("198.51.100.1", why)
        self.assertEqual(sbcloudflare.live_elsewhere(False, [], []), "")

    def test_tunnel_connectors_skips_pending_ones(self):
        class C:
            def get(self, path, need=None):
                assert path == "/accounts/a/cfd_tunnel/t/connections"
                return [{"id": "c1", "conns": [{"origin_ip": "198.51.100.1", "is_pending_reconnect": False}]},
                        {"id": "c2", "conns": [{"origin_ip": "198.51.100.2", "is_pending_reconnect": True}]},
                        {"id": "c3", "conns": []}]
        got = sbcloudflare.tunnel_connectors(C(), "a", "t")
        self.assertEqual([c["id"] for c in got], ["c1"])
        self.assertEqual(got[0]["origin_ips"], ["198.51.100.1"])

    def guard(self, docs, conns="down", cfg=None, own=()):
        cfg = dict({"BOXES": "birchbox=100.64.0.1 oakbox=100.64.0.2", "CF_ACCOUNT_ID": "a", "CF_TUNNEL_ID": "tun1"},
                   **(cfg or {}))

        def tc(c, acct, tid):
            if conns == "down":
                raise sbcloudflare.CFError("no token")
            return conns
        with mock.patch.object(adm, "tunnel_running", lambda: False), \
                mock.patch.object(adm, "fed_state", lambda: {"docs": docs, "applied": {}}), \
                mock.patch.object(adm, "fed_me", lambda c: "birchbox"), \
                mock.patch.object(sbcloudflare, "client", lambda cfg: None), \
                mock.patch.object(sbcloudflare, "tunnel_connectors", tc), \
                mock.patch.object(adm, "own_connector_ids", lambda: None if own is None else set(own)), \
                contextlib.redirect_stderr(io.StringIO()):
            return adm.public_guard(cfg)

    def test_both_count(self):
        now = int(time.time())
        docs = {"oakbox": roster("oakbox", "primary", ts=now, public="tun1")}
        # oakbox's connector is reconnecting: Cloudflare lists none for a moment, its roster still counts
        self.assertIn("oakbox runs", self.guard(docs, conns=[]))
        self.assertIn("running connector", self.guard({}, conns=[{"id": "c9", "origin_ips": ["198.51.100.1"]}]))
        self.assertEqual(self.guard({}, conns=[]), "")

    def test_not_knowing_never_switches_the_public_site_off(self):
        conn = [{"id": "11111111-2222-3333-4444-555555555555", "origin_ips": ["198.51.100.1"]}]
        with self.assertRaises(adm.GuardUnknown):  # its own log unreadable: can't tell its connector from another's
            self.guard({}, conns=conn, own=None)
        self.assertEqual(self.guard({}, conns=[], own=None), "")  # nothing listed: nothing to tell apart
        for boom in (adm.GuardUnknown("log unreadable"), RuntimeError("bug")):
            def raise_(cfg, e=boom):
                raise e
            with mock.patch.object(adm, "public_guard", raise_), contextlib.redirect_stdout(io.StringIO()) as out, \
                    self.assertRaises(SystemExit) as ex:
                adm.cmd_cloudflare_guard({}, type("A", (), {"take_over": False})())
            self.assertEqual(ex.exception.code, 2)
            self.assertIn("leaving it as it is", out.getvalue())
        with mock.patch.object(adm, "public_guard", lambda cfg: "oakbox runs the public site"), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as ex:
            adm.cmd_cloudflare_guard({}, type("A", (), {"take_over": False})())
        self.assertEqual(ex.exception.code, adm.GUARD_REFUSE)

    def test_own_connector_ids_read_since_this_boot(self):
        seen = []

        def fake(cmd, **kw):
            seen.append(cmd)
            return type("R", (), {"returncode": 0, "stdout": "INF Generated Connector ID: "
                                                             "11111111-2222-3333-4444-555555555555\n"})()
        with mock.patch.object(adm, "run", fake):
            self.assertEqual(adm.own_connector_ids(), {"11111111-2222-3333-4444-555555555555"})
        self.assertIn("-b", seen[0])
        self.assertFalse(any(str(x).startswith("--since") for x in seen[0]))  # a connector up for days still counts
        with mock.patch.object(adm, "run", lambda cmd, **kw: type("R", (), {"returncode": 1, "stdout": ""})()):
            self.assertIsNone(adm.own_connector_ids())
        def gone(cmd, **kw):
            raise OSError("no journalctl")
        with mock.patch.object(adm, "run", gone):
            self.assertIsNone(adm.own_connector_ids())

    def test_this_machines_own_connector_that_just_stopped_isnt_another_machine(self):
        mine = {"id": "11111111-2222-3333-4444-555555555555", "origin_ips": ["198.51.100.1"]}
        other = {"id": "66666666-7777-8888-9999-000000000000", "origin_ips": ["198.51.100.1"]}  # same router
        self.assertEqual(self.guard({}, conns=[mine], own={mine["id"]}), "")
        self.assertIn("running connector", self.guard({}, conns=[mine, other], own={mine["id"]}))
        log = "INF Starting tunnel\nINF Generated Connector ID: 11111111-2222-3333-4444-555555555555\n"
        with mock.patch.object(adm, "run", lambda cmd, **kw: type("R", (), {"returncode": 0, "stdout": log})()):
            self.assertEqual(adm.own_connector_ids(), {mine["id"]})

    def test_without_cloudflare_the_rosters_decide(self):
        now = int(time.time())
        self.assertIn("oakbox runs", self.guard({"oakbox": roster("oakbox", "primary", ts=now, public="tun1")}))
        self.assertEqual(self.guard({"oakbox": roster("oakbox", "primary", ts=now, public="tun2")}), "")
        self.assertEqual(self.guard({"oakbox": roster("oakbox", "primary", ts=now - 3600, public="tun1")}), "")
        with mock.patch.object(adm, "tunnel_running", lambda: True):
            self.assertEqual(adm.public_guard({"CF_ACCOUNT_ID": "", "CF_TUNNEL_ID": ""}), "")

    def test_installer(self):
        with open(os.path.join(ROOT, "install.sh")) as fh:
            text = fh.read()
        i = text.index('cloudflare guard "${TAKE_OVER[@]}"')
        self.assertLess(i, text.index("sb_enable sharedbox-cloudflared.service"))
        self.assertIn("--take-over-public-site) TAKE_OVER=(--take-over)", text)
        refused = text[text.index("not started on this machine because another machine runs it"):]
        self.assertLess(refused.index("disable --now sharedbox-cloudflared.service"), refused.index("\nelif"))
        # only the guard's own refusal (10) disables it; a crash (1) or "couldn't tell" neither starts nor disables it
        self.assertIn("(( CF_GUARD == 10 ))", text)
        self.assertEqual(adm.GUARD_REFUSE, 10)
        self.assertIn("(( CF_GUARD == 0 ))", text)
        unknown = text[text.index("(( CF_GUARD != 0 ))"):]
        unknown = unknown[:unknown.index("\nelif")]
        self.assertNotIn("systemctl", unknown)
        self.assertIn("left as it is", unknown)


class SharedPorts(unittest.TestCase):
    def test_a_port_something_listens_on_is_not_reused(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        cfg = dict(sb.DEFAULTS)
        lo, _ = sbshared.port_range(cfg)
        with mock.patch.object(sb, "SHARED_JSON", os.path.join(d, "shared.json")), \
                mock.patch.object(sbshared, "LOCK", os.path.join(d, ".lock")), \
                mock.patch.object(sbshared, "listening_ports", lambda: {lo}), \
                mock.patch.object(sb, "write_json", lambda p, data, mode=0o644, owner=None:
                                  pathlib.Path(p).write_text(json.dumps(data))):
            added, notes = sbshared.adopt(cfg, {"folio": {"port": lo, "cmd": [], "desc": "A group dashboard here"}})
        self.assertEqual(added, ["folio"])
        self.assertIn(f"port {lo} is taken here", notes[0])
        with open(os.path.join(d, "shared.json")) as fh:
            self.assertNotEqual(json.load(fh)["folio"]["port"], lo)

    def test_listening_ports(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "tcp")
        with open(p, "w") as fh:
            fh.write("  sl  local_address rem_address   st\n"
                     "   0: 00000000:4A39 00000000:0000 0A 0\n"
                     "   1: 0100007F:1F90 0100007F:9C40 01 0\n")
        self.assertEqual(sbshared.listening_ports((p,)), {0x4A39})


class MachinesCommand(unittest.TestCase):
    def test_parses_and_asks_first(self):
        box = sbtestenv.load_box()
        a = box.build_parser().parse_args(["machines", "main", "oakbox"])
        self.assertEqual((a.op, a.key, a.yes), ("main", "oakbox", False))
        sent = []
        with mock.patch.object(box.sb, "admin_users", lambda cfg: [box.ME.pw_name]), \
                mock.patch.object(box, "admin_request", lambda req, wait: sent.append(req) or {"ok": True}), \
                mock.patch.object(box.sys.stdin, "isatty", lambda: False):
            with self.assertRaises(SystemExit) as e:
                a.fn(a)
            self.assertIn("box machines main oakbox --yes", str(e.exception))
            self.assertEqual(sent, [])  # nothing asked of root without the person's yes
            a = box.build_parser().parse_args(["machines", "main", "OakBox", "--yes"])
            a.fn(a)
        self.assertEqual(sent, [{"action": "machines", "op": "main", "box": "oakbox", "force": False}])

    def test_box_follows_the_hand_over_job_until_it_finishes(self):
        box = sbtestenv.load_box()
        a = box.build_parser().parse_args(["machines", "main", "oakbox", "--yes"])
        answers = iter([{"ok": True, "running": True, "run": "r1"}, {"ok": True, "running": True},
                        {"ok": True, "finished": True, "message": "oakbox is the main machine now.", "notes": []}])
        sent = []
        out = io.StringIO()
        with mock.patch.object(box.sb, "admin_users", lambda cfg: [box.ME.pw_name]), \
                mock.patch.object(box, "admin_request", lambda req, wait: sent.append((req, wait)) or next(answers)), \
                mock.patch.object(box.time, "sleep", lambda s: None), contextlib.redirect_stdout(out):
            a.fn(a)
        self.assertEqual([r.get("op") for r, _ in sent], ["main", "main-status", "main-status"])
        self.assertEqual(sent[1][0]["run"], "r1")
        self.assertLessEqual(max(w for _, w in sent), 60)   # each request is short: the daemon stays free
        self.assertGreater(box.HANDOVER_FOLLOW_S, 30 + 90 + 45 + 260)   # longer than the hand-over's worst case
        self.assertIn("oakbox is the main machine now.", out.getvalue())

    def test_only_the_owner(self):
        box = sbtestenv.load_box()
        a = box.build_parser().parse_args(["machines", "main", "oakbox", "--yes"])
        with mock.patch.object(box.sb, "admin_users", lambda cfg: []):
            with self.assertRaises(SystemExit) as e:
                a.fn(a)
        self.assertIn("only the owner", str(e.exception))


class CrashFixerOnlyOnTheMainMachine(unittest.TestCase):
    def test_secondary_never_fixes(self):
        box = sbtestenv.load_box()
        with mock.patch.dict(box.CFG, {"BOX_ROLE": "secondary"}), \
                mock.patch.object(box, "crash_t3", side_effect=AssertionError("asked T3")):
            self.assertEqual(box.crash_tick(NOW)["fixer"], False)


class Crash(BaseException):
    """A kill (power loss, out-of-memory stop, the 04:00 reboot): not an error the code can catch. (finally blocks and
    with-exits still run here; locks are released either way, as flock is on a real kill.)"""


class TwoMachines(unittest.TestCase):
    """birchbox (main) hands the role to oakbox; both are faked in this process with their own state folders,
    signing keys and config. Requests between them go through the real signed power requests and checks, with
    the web server's wait for root's answer (WEB_WAIT); the package goes through sharedbox-web's real check; the
    take-over job systemd-run would start runs when the test says (jobs)."""

    BOXES = "birchbox=100.64.0.1 oakbox=100.64.0.2 elmbox=100.64.0.3"
    IPS = {"birchbox": "100.64.0.1", "oakbox": "100.64.0.2"}
    WEB_WAIT = 2.0   # sharedbox-web waits 60 s for root; the take-main answer must come well within it

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sbhandover-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.m = {}
        for name in ("birchbox", "oakbox"):
            d = os.path.join(self.tmp, name)
            for sub in ("fed", "gate/invites", "skills", "etc", "systemd"):
                os.makedirs(os.path.join(d, sub), exist_ok=True)
            key = os.path.join(d, "etc", "box_ed25519")
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
            conf = os.path.join(d, "etc", "sharedbox.conf")
            with open(conf, "w") as fh:
                fh.write(f"BOXES={self.BOXES}\n" + ("BOX_ROLE=secondary\n" if name == "oakbox" else ""))
            self.m[name] = {"dir": d, "key": key, "conf": conf, "passwd": {}, "events": [], "jobs": [],
                            "running": set()}
        for name in self.m:  # each trusts the other's key
            lines = []
            for o in self.m:
                if o != name:
                    with open(self.m[o]["key"] + ".pub") as fh:
                        lines.append(f.signer_line(o, fh.read()))
            with open(os.path.join(self.m[name]["dir"], "etc", "allowed_signers"), "w") as fh:
                fh.write("\n".join(lines) + "\n")
        real_write = sb.write_json
        self.real_write = real_write
        for p in (mock.patch.object(sb, "write_json", lambda path, data, mode=0o644, owner=None:
                                    real_write(path, data, mode)),
                  mock.patch.object(adm, "_secure_dir", lambda path, mode, owner=0: os.makedirs(path, exist_ok=True)),
                  mock.patch.object(adm, "gate_dirs", lambda: os.getgid()),
                  mock.patch.object(adm, "tunnel_running", lambda: False),
                  mock.patch.object(adm, "HANDOVER_WAIT_S", 1.0),
                  mock.patch.object(adm, "job_alive", lambda unit: unit in self.here()["running"] or
                                    any(un == unit for un, _ in self.here()["jobs"])),
                  mock.patch.object(adm, "_sleep", lambda s: time.sleep(0.01)),
                  mock.patch.object(adm, "_sync_sleep", lambda s: None),  # no wall-clock pacing between simulated syncs
                  mock.patch.object(sbshared, "ensure_base", lambda cfg: False),
                  mock.patch.object(sbshared, "_sctl", lambda *a: self.kill_point() or (True, "")),
                  mock.patch.object(sbshared, "listening_ports", lambda: set()),
                  mock.patch.object(sbpower, "post", self.post),
                  mock.patch.object(f, "fetch_handover", self.fetch),
                  # what fed_sync itself needs (the rest of it runs for real): rosters come from the other machine
                  mock.patch.object(f, "fetch", self.fetch_roster),
                  mock.patch.object(adm, "user_json", lambda pw, args, payload=None, timeout=120: {"ok": True}),
                  mock.patch.object(adm, "fed_autotrust", lambda *a: None),
                  mock.patch.object(adm, "fed_power", lambda *a: None),
                  mock.patch.object(sbpower, "self_report", lambda: None),
                  mock.patch.object(sb, "log_event", lambda kind, user=None, **kw: self.here()["events"].append(kind))):
            p.start()
            self.addCleanup(p.stop)
        self.cur = []
        self.run_jobs = True
        # birchbox: the main machine with two friends (one suspended, never copied), a group server, a skill, an invite
        b, o = self.m["birchbox"], self.m["oakbox"]
        b["passwd"] = {"dave": 2000, "kai": 2001}
        o["passwd"] = {"dave": 2000}
        self.put(b, "gecos.json", {"dave": "sharedbox", "kai": "sharedbox"})
        self.put(o, "gecos.json", {"dave": "sharedbox copy from birchbox"})
        self.put(b, "users.json", {"users": {
            "dave": {"uid": 2000, "status": "active", "email": "dave@example.net", "created": 1},
            "kai": {"uid": 2001, "status": "suspended", "email": "kai@example.net", "created": 2}}})
        self.put(o, "users.json", {"users": {"dave": {"uid": 2000, "status": "active", "home_box": "birchbox"}}})
        self.put(b, "shared.json", {"folio": {"port": 19001, "cmd": ["./start.sh"], "created_by": "dave",
                                              "desc": "A dashboard for the whole group", "created": 1}})
        os.makedirs(os.path.join(b["dir"], "skills", "council"))
        with open(os.path.join(b["dir"], "skills", "council", "SKILL.md"), "w") as fh:
            fh.write("---\nname: council\ndescription: x\n---\nbody\n")
        self.inv = "a" * 64
        self.put(b, os.path.join("gate", "invites", self.inv + ".json"),
                 {"hash": self.inv, "email": "ada@example.net", "expires": time.time() + 3600})
        docs = {}
        for n in self.m:  # each machine's published roster, as fed-sync last wrote it
            with self.on(n):
                users = {k: u(v, home="birchbox") for k, v in self.m[n]["passwd"].items()}
                docs[n] = f.build_roster(n, "primary" if n == "birchbox" else "secondary", users,
                                         time.time_ns() // 1_000_000, int(time.time()))
                real_write(adm.FED_ROSTER, f.wire(docs[n], adm.FED_KEY), 0o644)
        for n in self.m:  # and what each last got from the other
            self.put(self.m[n], os.path.join("fed", "state.json"),
                     {"docs": {o: d for o, d in docs.items() if o != n}, "serial": {}, "applied": {}, "linked": {},
                      "log": []})

    def put(self, m, rel, data):
        with open(os.path.join(m["dir"], rel), "w") as fh:
            json.dump(data, fh)

    def get(self, name, rel):
        with open(os.path.join(self.m[name]["dir"], rel)) as fh:
            return json.load(fh)

    def conf(self, name):
        with open(self.m[name]["conf"]) as fh:
            return fh.read()

    def here(self):
        return self.m[self.cur[-1]]

    def kill_point(self):
        """Called before every durable change (CrashSafety kills there)."""

    def gecos(self, m):
        if isinstance(m, str):
            m = self.m[m]
        try:
            with open(os.path.join(m["dir"], "gecos.json")) as fh:
                return json.load(fh)
        except FileNotFoundError:
            return {}

    def state(self, name):
        try:
            return self.get(name, os.path.join("fed", "handover-state.json"))
        except FileNotFoundError:
            return {}

    def fake_run(self, m):
        def run(cmd, check=True, **kw):
            self.kill_point()  # every command (usermod, systemctl, systemd-run) changes something
            m["events"].append(" ".join(cmd))
            if cmd[0] == "systemd-run":
                m["jobs"].append((cmd[cmd.index("--unit") + 1], cmd[-1]))
            if cmd[:2] == ["usermod", "-c"]:
                g = self.gecos(m)
                g[cmd[3]] = cmd[2]
                with open(os.path.join(m["dir"], "gecos.json"), "w") as fh:
                    json.dump(g, fh)
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        return run

    @contextlib.contextmanager
    def on(self, name):
        """Run as machine `name`: its paths, key, config and accounts."""
        m, d = self.m[name], self.m[name]["dir"]
        cfg = REAL_LOAD(m["conf"])
        pw = lambda n, uid: type("P", (), {"pw_name": n, "pw_uid": uid, "pw_gecos": self.gecos(m).get(n, ""),  # noqa: E731
                                           "pw_dir": os.path.join(d, "home", n)})()

        def getpwnam(n):
            if n not in m["passwd"]:
                raise KeyError(n)
            return pw(n, m["passwd"][n])
        patches = [mock.patch.object(sb, k, v) for k, v in {
            "STATE_DIR": d, "REGISTRY": os.path.join(d, "users.json"), "SHARED_JSON": os.path.join(d, "shared.json"),
            "SKILLS_SHARED": os.path.join(d, "skills"), "GATE_DIR": os.path.join(d, "gate"), "CONF_PATH": m["conf"],
            "load_config": lambda path=None: REAL_LOAD(m["conf"]),
            "friend_users": lambda reg=None: {n: dict(r, uid=m["passwd"][n]) for n, r in
                                              sb.read_json(os.path.join(d, "users.json"))["users"].items()
                                              if n in m["passwd"]}}.items()]
        patches += [mock.patch.object(adm, k, v) for k, v in {
            "FED_KEY": m["key"], "FED_SIGNERS": os.path.join(d, "etc", "allowed_signers"),
            "FED_ROSTER": os.path.join(d, "fed", "roster.json"), "FED_STATE": os.path.join(d, "fed", "state.json"),
            "HANDOVER_FILE": os.path.join(d, "fed", "handover.json"),
            "HANDOVER_STATE": os.path.join(d, "fed", "handover-state.json"), "FED_LOCK": os.path.join(d, "fed", ".lock"),
            "HANDOVER_RUN": os.path.join(d, "fed", "handover-run.json"),
            "HANDOVER_HISTORY": os.path.join(d, "fed", "handover-history.json"),
            "HANDOVER_ABANDONED": os.path.join(d, "fed", "handover-abandoned.json"),
            **{k: os.path.join(d, "fed", v) for k, v in {"BOOK": "machines.json", "MACHINES_BOOK": "machines.json", "JOINS": "joins.json",
               "JOINS_VIEW": "joins-view.json", "SYNC_ASKED": "sync-asked", "FED_DRIFT": "settings-drift.json"}.items()},
            "ACCOUNT_LOCK": os.path.join(d, ".accounts.lock"), "POWER_FILE": os.path.join(d, "fed", "power.json"),
            "POWER_NONCES": os.path.join(d, "fed", "nonces.json"), "fed_me": lambda c: name,
            "run": self.fake_run(m), "installed_commit": lambda: m.get("commit", "abc123"),
            # account limits are systemd drop-ins: never this machine's real ones (the paths are a backstop)
            "write_dropins": lambda *a, **kw: None, "remove_dropins": lambda *a, **kw: None,
            "SYSTEMD_DIR": os.path.join(d, "etc", "systemd-system")}.items()]
        patches.append(mock.patch.object(sb, "RUNTIME_CONTROL", os.path.join(d, "etc", "systemd-control")))
        patches += [mock.patch.object(sbshared, "LOCK", os.path.join(d, ".shared.lock")),
                    mock.patch.object(sbshared, "SYSTEMD_DIR", os.path.join(d, "systemd")),
                    mock.patch.object(adm.pwd, "getpwall", lambda: [pw(n, v) for n, v in m["passwd"].items()]),
                    mock.patch.object(adm.pwd, "getpwnam", getpwnam),
                    # this machine's own groups never decide anything here
                    mock.patch.object(adm.grp, "getgrall", lambda: []),
                    mock.patch.object(adm.grp, "getgrgid", lambda g: (_ for _ in ()).throw(KeyError(g))),
                    mock.patch.object(adm.grp, "getgrnam", lambda n: (_ for _ in ()).throw(KeyError(n)))]
        self.cur.append(name)
        try:
            with contextlib.ExitStack() as st:
                for p in patches:
                    st.enter_context(p)
                yield cfg
        finally:
            self.cur.pop()

    def post(self, ip, port, w, timeout=20):
        """sbpower.post: the request reaches the machine with that address; its web server waits WEB_WAIT for
        root's answer and says "busy" after that (as spool_call does after 60 s)."""
        frm = self.cur[-1]
        to = next(n for n, a in self.IPS.items() if a == ip)
        if self.m[to].get("down"):
            return {"ok": False, "error": "not reachable"}
        hook = self.m[to].get("on_request")
        if hook:
            hook(json.loads(w["doc"]))
        t0 = time.time()
        try:
            with self.on(to) as cfg:
                res = adm.handle_peer_power(cfg, "r1", {"action": "peer-power", "wire": w, "ip": self.IPS[frm]})
                if self.run_jobs:  # the job systemd-run started on that machine runs now
                    self.jobs(to)
        except Crash:  # the machine asked went down, and its jobs with it
            self.m[to]["jobs"].clear()
            self.m[to]["running"].clear()
            return {"ok": False, "error": "not reachable"}
        if time.time() - t0 > self.WEB_WAIT:
            return {"ok": False, "error": "this machine is busy; try again in a minute"}
        return json.loads(json.dumps(res))

    def jobs(self, name):
        """Run the jobs systemd-run started on `name`, as their units would."""
        m = self.m[name]
        while m["jobs"]:
            unit, sub = m["jobs"].pop(0)
            m["running"].add(unit)
            try:
                with self.on(name) as cfg:
                    {"fed-take-main": adm.fed_take_main_run, "fed-handover-job": lambda c: adm.cmd_fed_handover_job(
                        c, None)}[sub](cfg)
            finally:
                m["running"].discard(unit)

    def fetch(self, ip, port, hid, timeout=60):
        """sbfed.fetch_handover: GET /api/peer/handover?id= from the machine at ip, through sharedbox-web's check."""
        frm = next(n for n, a in self.IPS.items() if a == ip)
        with mock.patch.object(sbwebmachines, "HANDOVER_FILE", os.path.join(self.m[frm]["dir"], "fed", "handover.json")), \
                mock.patch.dict(sbwebcore.CFG, {"BOXES": self.BOXES}):
            body = sbwebmachines.handover_body(self.IPS[self.cur[-1]], hid)
        return (json.loads(body), "") if body else (None, "nothing offered (the hand-over ended?)")

    def fetch_roster(self, ip, port, timeout=None):
        """sbfed.fetch: the other machine's published roster (as its web server serves it)."""
        name = next((n for n, a in self.IPS.items() if a == ip), None)
        if name is None or self.m[name].get("down"):
            return None, "not reachable"
        try:
            return self.get(name, os.path.join("fed", "roster.json")), ""
        except FileNotFoundError:
            return None, "no roster"

    def sync(self, name):
        """One real fed-sync on `name`."""
        with self.on(name) as cfg:
            adm.fed_sync(cfg)

    def roster_of(self, name):
        return json.loads(self.get(name, os.path.join("fed", "roster.json"))["doc"])

    def handover(self, **kw):
        with self.on("birchbox") as cfg:
            return adm.fed_handover(cfg, "oakbox", "ada", **kw)

    def finish(self, now=None):
        with self.on("birchbox") as cfg:
            st = adm.fed_state()
            role = adm.fed_finish_handover(cfg, st, "birchbox", now or time.time(),
                                           {"dave": {"uid": 2000}, "kai": {"uid": 2001}})
            return role, st



@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
class HandOver(TwoMachines):
    def test_hand_over(self):
        res = self.handover()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["taken"], ["dave"])
        self.assertIn("email and Telegram settings to oakbox now", res["message"])
        self.assertIn("the owner T3 port", res["message"])   # left behind, the owner lost T3 on the public site
        self.assertIn("run box machines main birchbox on oakbox", res["message"])
        # oakbox: the main machine, with the full records (emails), the group server (unit written, not started),
        # the skill, the invite; its roster says so at once
        o = self.get("oakbox", "users.json")["users"]
        self.assertEqual(o["dave"]["email"], "dave@example.net")
        self.assertNotIn("home_box", o["dave"])
        self.assertNotIn("kai", o)  # suspended, never copied: stays on birchbox
        self.assertIn("BOX_ROLE=primary", self.conf("oakbox"))
        self.assertEqual(self.get("oakbox", "shared.json")["folio"]["cmd"], ["./start.sh"])
        self.assertTrue(os.path.exists(os.path.join(self.m["oakbox"]["dir"], "systemd", sbshared.unit("folio"))))
        self.assertFalse(any("enable" in e or "start sb-shared" in e for e in self.m["oakbox"]["events"]))
        self.assertTrue(os.path.exists(os.path.join(self.m["oakbox"]["dir"], "skills", "council", "SKILL.md")))
        self.assertTrue(os.path.exists(os.path.join(self.m["oakbox"]["dir"], "gate", "invites", self.inv + ".json")))
        ro = self.roster_of("oakbox")
        hid = self.state("birchbox")["hid"]
        self.assertEqual((ro["role"], ro["handover"], ro["users"]["dave"]["home"]),
                         ("primary", {"from": "birchbox", "at": self.state("oakbox")["at"], "id": f.public_id(hid)},
                          "oakbox"))
        self.assertNotIn(hid, json.dumps(ro))  # the secret id never shows in a roster
        # birchbox: a secondary whose dave is a copy from oakbox; kai stays its own; the invite moved away
        b = self.get("birchbox", "users.json")["users"]
        self.assertEqual(b["dave"]["home_box"], "oakbox")
        self.assertNotIn("home_box", b["kai"])
        self.assertIn("BOX_ROLE=secondary", self.conf("birchbox"))
        self.assertFalse(os.path.exists(os.path.join(self.m["birchbox"]["dir"], "gate", "invites", self.inv + ".json")))
        rb = self.roster_of("birchbox")
        self.assertEqual((rb["role"], rb["handover"]["to"], rb["handover"]["id"]), ("secondary", "oakbox",
                                                                                     f.public_id(hid)))
        self.assertFalse(os.path.exists(os.path.join(self.m["birchbox"]["dir"], "fed", "handover.json")))
        self.assertTrue(any(n.startswith("handover-backup-") for n in os.listdir(
            os.path.join(self.m["oakbox"]["dir"], "fed"))))
        self.assertIn("main_handed_over", self.m["birchbox"]["events"])
        self.assertIn("sharedbox copy from oakbox", " ".join(self.m["birchbox"]["events"]))
        self.assertNotIn(hid, " ".join(self.m["oakbox"]["events"]))  # never on a command line
        # a third machine sees both rosters: one main machine, and its copy of dave moves to oakbox
        docs = {"birchbox": rb, "oakbox": ro}
        self.assertEqual(f.primaries(docs, time.time()), ["oakbox"])
        local = {"dave": {"uid": 2000, "status": "active", "home_box": "birchbox"}}
        self.assertEqual(f.plan_accounts(ro, local, {"dave": 2000}, 2000, 2999, docs)[0], ("rehome", "dave", "birchbox"))
        # and asking again changes nothing: birchbox isn't the main machine any more
        with self.on("birchbox") as cfg:
            self.assertIn("isn't the main machine", adm.fed_handover(cfg, "oakbox", "ada")["error"])

    def test_take_main_answers_within_the_web_wait_even_when_the_take_over_is_slow(self):
        # the take-over itself is slow (more than the web server waits): take-main still answers at once, and
        # birchbox follows the job through main-check until it is done
        real = adm.fed_take_main_run

        def slow(cfg):
            time.sleep(self.WEB_WAIT + 0.2)
            return real(cfg)
        self.run_jobs = False
        answers = []
        orig_post = self.post

        def post(ip, port, w, timeout=20):
            op = json.loads(w["doc"])["op"]
            res = orig_post(ip, port, w, timeout)
            answers.append((op, res))
            if op == "take-main":
                self.jobs("oakbox")
            return res
        with mock.patch.object(sbpower, "post", post), mock.patch.object(adm, "fed_take_main_run", slow), \
                mock.patch.object(adm, "HANDOVER_WAIT_S", 10.0):
            res = self.handover()
        take = [r for op, r in answers if op == "take-main"]
        self.assertEqual(take, [{"ok": True, "accepted": True, "machine": "oakbox"}])
        self.assertTrue(res["ok"], res)
        self.assertIn("BOX_ROLE=secondary", self.conf("birchbox"))

    def test_refusals_change_nothing(self):
        before = {n: (self.conf(n), self.get(n, "users.json")) for n in self.m}

        def same():
            for n in self.m:
                self.assertEqual((self.conf(n), self.get(n, "users.json")), before[n])
            self.assertFalse(os.path.exists(os.path.join(self.m["birchbox"]["dir"], "fed", "handover.json")))
            self.assertFalse(self.state("birchbox").get("pending"))
        self.m["oakbox"]["commit"] = "def456"
        self.assertIn("another treehouse version", self.handover()["error"])
        same()
        self.m["oakbox"]["commit"] = "abc123"
        self.m["birchbox"]["passwd"]["eve"] = 2003   # an active friend oakbox has no copy of yet
        users = self.get("birchbox", "users.json")
        users["users"]["eve"] = {"uid": 2003, "status": "active"}
        self.put(self.m["birchbox"], "users.json", users)
        before["birchbox"] = (before["birchbox"][0], users)
        self.assertIn("eve has no account here", self.handover()["error"])
        same()
        self.m["oakbox"]["down"] = True
        self.assertIn("Couldn't reach oakbox", self.handover()["error"])
        same()

    def test_force_skips_only_the_version_check(self):
        self.m["oakbox"]["commit"] = "def456"
        with self.on("birchbox"):
            sb.write_json(adm.HANDOVER_STATE, {"to": "oakbox", "hid": HID, "pending": True, "at": int(time.time()),
                                               "started": int(time.time())})
        self.assertIn("isn't confirmed yet", self.handover(force=True)["error"])
        with self.on("birchbox"):
            os.unlink(adm.HANDOVER_STATE)
        self.assertTrue(self.handover(force=True)["ok"])

    def test_a_second_request_while_this_one_checked_is_caught_under_the_lock(self):
        def another(doc):  # while this request's preflight asks oakbox, another one starts a hand-over
            if doc["op"] == "main-check" and not self.state("birchbox"):
                self.put(self.m["birchbox"], os.path.join("fed", "handover-state.json"),
                         {"to": "oakbox", "hid": HID, "pending": True, "at": int(time.time()),
                          "started": int(time.time())})
        self.m["oakbox"]["on_request"] = another
        res = self.handover()
        self.assertIn("isn't confirmed yet", res["error"])
        self.assertFalse(self.m["oakbox"]["jobs"])
        self.assertNotIn("BOX_ROLE=primary", self.conf("oakbox"))

    def test_take_main_only_from_the_main_machine_it_follows(self):
        st = self.get("oakbox", os.path.join("fed", "state.json"))
        st["docs"]["birchbox"]["role"] = "secondary"  # oakbox doesn't see birchbox as the main machine
        self.put(self.m["oakbox"], os.path.join("fed", "state.json"), st)
        res = self.handover()
        self.assertIn("doesn't follow this machine", res["error"])
        # and asked directly (signed by birchbox), oakbox refuses too
        with self.on("birchbox") as cfg:
            r = adm.power_ask(cfg, "oakbox", "take-main", {"id": HID}, "ada")
        self.assertTrue(r.get("refused"))
        self.assertIn("doesn't follow birchbox", r["error"])
        self.assertNotIn("BOX_ROLE=primary", self.conf("oakbox"))

    def test_a_copy_from_another_machine_is_never_replaced(self):
        users = self.get("oakbox", "users.json")
        users["users"]["dave"]["home_box"] = "elmbox"   # oakbox's dave is elmbox's friend, not birchbox's
        self.put(self.m["oakbox"], "users.json", users)
        res = self.handover()
        self.assertIn("not a copy from birchbox", res["error"])
        self.assertEqual(self.get("oakbox", "users.json"), users)

    def test_refused_by_the_new_machine(self):
        with mock.patch.object(f, "fetch_handover", lambda ip, port, hid, timeout=60: (None, "not reachable")):
            res = self.handover()
        self.assertFalse(res["ok"])
        self.assertIn("oakbox didn't take over: couldn't get the package from birchbox", res["error"])
        self.assertIn("Nothing changed", res["error"])
        self.assertIn("BOX_ROLE=secondary", self.conf("oakbox"))
        self.assertNotIn("BOX_ROLE=secondary", self.conf("birchbox"))
        self.assertFalse(self.state("birchbox").get("pending"))
        self.assertFalse(os.path.exists(os.path.join(self.m["birchbox"]["dir"], "fed", "handover.json")))

    def test_package_signed_by_another_key_is_refused(self):
        other = os.path.join(self.tmp, "other")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", other], check=True)
        real = self.fetch

        def forged(ip, port, hid, timeout=60):
            w, why = real(ip, port, hid, timeout)
            return (f.wire(json.loads(w["doc"]), other), "") if w else (w, why)
        with mock.patch.object(f, "fetch_handover", forged):
            res = self.handover()
        self.assertIn("bad signature", res["error"])
        self.assertNotIn("BOX_ROLE=primary", self.conf("oakbox"))

    def test_a_failure_half_way_puts_everything_back(self):
        before = (self.conf("oakbox"), self.get("oakbox", "users.json"))

        def broken(cfg, servers, by=""):
            raise OSError("disk full")
        with mock.patch.object(sbshared, "adopt", broken):
            res = self.handover()
        self.assertIn("oakbox didn't take over", res["error"])
        self.assertIn("put everything back", res["error"])
        self.assertEqual((self.conf("oakbox"), self.get("oakbox", "users.json")), before)
        self.assertEqual(self.state("oakbox")["state"], "failed")
        self.assertNotIn("BOX_ROLE=secondary", self.conf("birchbox"))
        self.assertFalse(os.path.exists(os.path.join(self.m["oakbox"]["dir"], "gate", "invites", self.inv + ".json")))
        self.assertFalse(os.path.exists(os.path.join(self.m["oakbox"]["dir"], "skills", "council")))

    def test_unconfirmed_then_settled_by_asking_the_new_machine(self):
        self.run_jobs = False   # the take-over job hasn't run when birchbox stops waiting
        res = self.handover()
        self.assertTrue(res.get("unconfirmed"), res)
        self.assertTrue(self.state("birchbox").get("pending"))
        self.assertNotIn("BOX_ROLE=secondary", self.conf("birchbox"))
        self.assertTrue(adm.roster_handover(self.state("birchbox"))["pending"])  # "handing over" while it runs
        self.assertEqual(self.finish()[0], "primary")  # still taking over: nothing decided
        self.assertTrue(self.state("birchbox").get("pending"))
        # oakbox's job runs late but still gets the package (as if it had fetched it before birchbox withdrew it)
        self.m["oakbox"]["jobs"] = []
        hs = self.state("birchbox")
        with self.on("birchbox") as cfg:
            doc = adm.handover_package(cfg, "birchbox", "oakbox", hs["hid"], hs["at"])[0]
            sb.write_json(adm.HANDOVER_FILE, f.wire(doc, adm.FED_KEY))
        self.jobs_now("oakbox")
        with self.on("birchbox"):
            os.unlink(adm.HANDOVER_FILE)
        self.assertEqual(self.state("oakbox")["state"], "done")
        role, st = self.finish()
        self.assertEqual(role, "secondary")
        self.assertFalse(self.state("birchbox").get("pending"))
        self.assertEqual(self.get("birchbox", "users.json")["users"]["dave"]["home_box"], "oakbox")
        self.assertIn("BOX_ROLE=secondary", self.conf("birchbox"))

    def jobs_now(self, name):
        with self.on(name) as cfg:
            return adm.fed_take_main_run(cfg)

    def test_an_unconfirmed_hand_over_is_never_dropped_without_an_answer(self):
        self.run_jobs = False
        self.handover()
        self.m["oakbox"]["down"] = True
        role, st = self.finish(time.time() + 2 * 3600)    # an hour later, oakbox can't be asked
        self.assertEqual(role, "primary")
        self.assertTrue(self.state("birchbox").get("pending"))   # kept: oakbox may have taken over
        self.assertIn("still not confirmed after an hour", " ".join(st["log"]))
        # oakbox answers: its job failed (the package was gone) -> dropped, nothing changed
        self.m["oakbox"]["down"] = False
        self.jobs_now("oakbox")
        self.assertEqual(self.state("oakbox")["state"], "failed")
        self.finish(time.time() + 2 * 3600)
        self.assertFalse(self.state("birchbox").get("pending"))
        self.assertNotIn("BOX_ROLE=primary", self.conf("oakbox"))

    def test_a_take_over_that_died_before_it_began_is_dropped_once_its_job_is_gone(self):
        self.run_jobs = False
        self.handover()   # oakbox said yes, then went down before its job ran: its state still says "taking"
        self.m["oakbox"]["jobs"] = []
        self.assertEqual(self.finish()[0], "primary")
        self.assertTrue(self.state("birchbox").get("pending"))   # too early: systemd may not show the job yet
        hs = self.state("oakbox")
        self.put(self.m["oakbox"], os.path.join("fed", "handover-state.json"),
                 dict(hs, started=hs["started"] - adm.JOB_GRACE_S - 1))
        self.assertEqual(self.finish()[0], "primary")
        self.assertFalse(self.state("birchbox").get("pending"))
        self.assertNotIn("BOX_ROLE=primary", self.conf("oakbox"))

    def test_dropped_at_once_when_the_take_main_never_reached_the_new_machine(self):
        # birchbox was killed after writing its pending state, before take-main: oakbox has no record of it
        with self.on("birchbox"):
            sb.write_json(adm.HANDOVER_STATE, {"to": "oakbox", "hid": HID, "pending": True,
                                               "at": int(time.time()), "started": int(time.time())})
        self.assertEqual(self.finish()[0], "primary")
        self.assertFalse(self.state("birchbox").get("pending"))

    def test_lost_answer_settled_by_the_roster_when_the_new_machine_cant_be_asked(self):
        self.run_jobs = False
        self.handover()
        hs = self.state("birchbox")
        with self.on("birchbox") as cfg:
            sb.write_json(adm.HANDOVER_FILE, f.wire(adm.handover_package(cfg, "birchbox", "oakbox", hs["hid"],
                                                                         hs["at"])[0], adm.FED_KEY))
        self.jobs_now("oakbox")
        self.m["oakbox"]["down"] = True
        st = self.get("birchbox", os.path.join("fed", "state.json"))
        st["docs"]["oakbox"] = self.roster_of("oakbox")
        self.put(self.m["birchbox"], os.path.join("fed", "state.json"), st)
        self.assertEqual(self.finish()[0], "secondary")

    def test_web_serves_the_package_only_to_its_machine_with_the_id(self):
        path = os.path.join(self.tmp, "handover.json")
        with open(path, "w") as fh:
            json.dump({"doc": json.dumps({"to": "oakbox", "id": HID}), "sig": "x"}, fh)
        with mock.patch.object(sbwebmachines, "HANDOVER_FILE", path), mock.patch.dict(sbwebcore.CFG, {"BOXES": self.BOXES}):
            self.assertIsNotNone(sbwebmachines.handover_body("100.64.0.2", HID))
            self.assertIsNotNone(sbwebmachines.handover_body("::ffff:100.64.0.2", HID))
            # any account on oakbox shares its address: without the id it gets nothing
            self.assertIsNone(sbwebmachines.handover_body("100.64.0.2", ""))
            self.assertIsNone(sbwebmachines.handover_body("100.64.0.2", "f" * 32))
            self.assertIsNone(sbwebmachines.handover_body("100.64.0.2", f.public_id(HID)))   # the roster's form isn't it
            self.assertIsNone(sbwebmachines.handover_body("100.64.0.3", HID))
            self.assertIsNone(sbwebmachines.handover_body("127.0.0.1", HID))
            os.unlink(path)
            self.assertIsNone(sbwebmachines.handover_body("100.64.0.2", HID))

KILLED, NO_KILL = 17, 3


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
class CrashSafety(TwoMachines):
    """A machine killed before any one of its durable changes during a hand-over, at every such point on birchbox and
    on oakbox, then both run real fed-syncs: exactly one is the main machine, nothing is left pending, the rosters a
    third machine reads agree, and each machine's files match that outcome (all of the hand-over, or none of it).

    Kill points are found, not listed: every os.replace / os.rename / os.unlink / os.rmdir / shutil.rmtree and every
    command (usermod, systemctl, systemd-run, daemon-reload) is one, so a new write can't be missed. Two kinds of
    kill: an exception nothing catches (the other machine carries on), and a real one (os._exit in a child process:
    no finally block, no with-exit runs; flocks are released as on a real kill). Recovery itself is killed too, at
    every point, from every distinct half-done state."""

    PRIMITIVES = ((os, "replace"), (os, "rename"), (os, "unlink"), (os, "rmdir"), (shutil, "rmtree"))

    def setUp(self):
        super().setUp()
        self.arm, self.count, self.hard = None, 0, False
        for mod, name in self.PRIMITIVES:
            p = mock.patch.object(mod, name, self.counted(getattr(mod, name)))
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(adm, "JOB_GRACE_S", 0)
        p.start()
        self.addCleanup(p.stop)
        for _ in range(2):  # the steady state the machines are in before anyone hands over
            self.sync("oakbox")
            self.sync("birchbox")
        self.snap = os.path.join(tempfile.mkdtemp(prefix="sbhandover-snap-"), "s")
        self.addCleanup(shutil.rmtree, os.path.dirname(self.snap), True)
        shutil.copytree(self.tmp, self.snap)
        self.before = {n: self.files(n) for n in self.m}
        self.snap_tree = self.tree(self.snap)

    # every run's own bookkeeping, which changes whatever the outcome
    BOOKKEEPING = re.compile(r"[a-z]+/(fed/(state|roster|handover-state|handover-run|handover-history|"
                             r"handover-abandoned|power|nonces|machines|settings-drift)\.json(\.lock)?|fed/handover-backup-[^/]+(/.*)?|"
                             r"fed/\.lock|users\.json\.copy|\.accounts\.lock|\.shared\.lock|etc/\.sharedbox\.conf\.lock)$")
    # what the hand-over itself changes (compared in detail by converged)
    HANDOVER = re.compile(r"[a-z]+/(users\.json|shared\.json|gecos\.json|etc/sharedbox\.conf|"
                          r"(gate/invites|skills|systemd)/.+)$")

    @staticmethod
    def tree(root):
        """{relpath: content} of every file under root, JSON by its value (a rewrite may format it differently); a
        real kill mid-write leaves inert .tmp- files: skipped."""
        out = {}
        for r, _ds, fs in os.walk(root):
            for x in fs:
                p = os.path.join(r, x)
                if any(part.startswith(".tmp-") for part in os.path.relpath(p, root).split(os.sep)):
                    continue
                with open(p, "rb") as fh:
                    data = fh.read()
                if p.endswith(".json"):
                    with contextlib.suppress(ValueError):
                        data = json.loads(data)
                out[os.path.relpath(p, root)] = data
        return out

    def written(self):
        """The files this run changed, added or removed (on either machine), from the whole tree: a new write
        anywhere shows up here without a list to keep."""
        now = self.tree(self.tmp)
        empty = lambda v: None if v in ({}, []) else v  # noqa: E731 - a missing JSON file and an empty one mean the same
        return {k for k in set(now) | set(self.snap_tree) if empty(now.get(k)) != empty(self.snap_tree.get(k))}

    def kill_point(self):
        if self.arm and self.cur and self.cur[-1] == self.arm[0]:
            self.count += 1
            if self.count == self.arm[1]:
                self.arm = None
                if self.hard:
                    os._exit(KILLED)
                raise Crash()

    def counted(self, fn):
        def change(*a, **kw):
            self.kill_point()
            return fn(*a, **kw)
        return change

    def reset(self):
        shutil.rmtree(self.tmp)
        shutil.copytree(self.snap, self.tmp)
        for m in self.m.values():
            m.update(events=[], jobs=[], running=set())
        self.arm, self.count = None, 0

    def files(self, name):
        """Everything a hand-over may change on `name`."""
        d = self.m[name]["dir"]
        out = {}
        for rel in ("users.json", "shared.json"):
            try:
                with open(os.path.join(d, rel)) as fh:
                    out[rel] = json.load(fh)
            except FileNotFoundError:
                out[rel] = {} if rel == "shared.json" else None  # no group servers either way
        out["role"] = f.role(REAL_LOAD(self.m[name]["conf"]))
        for sub in ("gate/invites", "skills", "systemd"):
            out[sub] = sorted(os.path.relpath(os.path.join(r, x), os.path.join(d, sub))
                              for r, ds, fs in os.walk(os.path.join(d, sub)) for x in ds + fs
                              if not x.startswith(".tmp-"))  # a real kill mid-write leaves an inert temp file
        out["gecos"] = self.gecos(name)
        return out

    def killed(self, fn, side, n, hard):
        """Run fn with `side` killed before its n-th change. True if the kill happened."""
        if not hard:
            self.arm, self.count = (side, n), 0
            try:
                fn()
            except Crash:
                pass
            crashed, self.arm = self.arm is None, None
            return crashed
        pid = os.fork()
        if pid == 0:  # the child is the machines; a kill ends it on the spot
            code = 4
            try:
                self.hard, self.arm, self.count = True, (side, n), 0
                fn()
                code = NO_KILL
            finally:
                os._exit(code)
        _, status = os.waitpid(pid, 0)
        code = os.waitstatus_to_exitcode(status)
        self.assertIn(code, (KILLED, NO_KILL), f"the child failed ({code}) with {side} killed at {n}")
        return code == KILLED

    def hand_over_via_job(self):
        """What box machines main does: the admin daemon starts the job, which runs at once."""
        try:
            with self.on("birchbox") as cfg:
                res = adm.machines_main_start(cfg, "ada", "oakbox", False)
        except Crash:
            return
        try:
            self.jobs("birchbox")
        except Crash:
            self.m["birchbox"]["jobs"].clear()
            with self.on("birchbox") as cfg:  # box machines main is told it stopped, never "running" forever
                self.assertFalse(adm.machines_main_status(cfg, res["run"]).get("running"))

    def settle(self, rounds=2):
        """Both machines are back (nothing of theirs still runs) and run real fed-syncs. A sync a kill stops is
        simply stopped (the machine restarts)."""
        for m in self.m.values():
            m["jobs"].clear()
            m["running"].clear()
        for _ in range(rounds):
            for name in ("oakbox", "birchbox"):
                try:
                    self.sync(name)
                except Crash:
                    pass

    def signature(self):
        """The half-done state a kill left: what the journals say, and the roles."""
        ha, hb = self.state("birchbox"), self.state("oakbox")
        return (bool(ha.get("pending")), bool(ha.get("stepping")), ha.get("to") and not ha.get("pending"),
                hb.get("state"), bool(hb.get("switched")), self.files("birchbox")["role"],
                self.files("oakbox")["role"], os.path.exists(os.path.join(self.m["birchbox"]["dir"], "fed",
                                                                          "handover.json")))

    def converged(self, label):
        self.settle()
        a, b = self.files("birchbox"), self.files("oakbox")
        ha, hb = self.state("birchbox"), self.state("oakbox")
        self.assertFalse(ha.get("pending") or ha.get("stepping"), (label, ha))
        self.assertFalse(adm.taking_over(hb), (label, hb))
        self.assertFalse(os.path.exists(os.path.join(self.m["birchbox"]["dir"], "fed", "handover.json")), label)
        self.assertEqual(sorted([a["role"], b["role"]]), ["primary", "secondary"], label)
        if label == "no kill":
            for n in ("birchbox", "oakbox"):
                self.assertEqual(self.get(n, "users.json.copy"), self.get(n, "users.json"), n)
        docs = {"birchbox": self.roster_of("birchbox"), "oakbox": self.roster_of("oakbox")}
        main = "oakbox" if b["role"] == "primary" else "birchbox"
        self.assertEqual(f.primaries(docs, time.time()), [main], label)  # a third machine sees one main machine
        plan = f.plan_accounts(docs[main], {"dave": {"uid": 2000, "status": "active", "home_box": "birchbox"}},
                               {"dave": 2000}, 2000, 2999, docs)
        other = {k for k in self.written() if not self.BOOKKEEPING.match(k)}
        if main == "birchbox":  # none of it: every file the run touched is back as it was (bookkeeping aside)
            self.assertEqual(other, set(), label)
            self.assertEqual(b, self.before["oakbox"], label)
            self.assertEqual(a, self.before["birchbox"], label)
            self.assertNotIn(("rehome", "dave", "birchbox"), plan, label)
        else:  # all of it, and nothing the hand-over doesn't change
            self.assertEqual({k for k in other if not self.HANDOVER.match(k)}, set(), label)
            self.assertEqual((hb.get("state"), bool(hb.get("switched"))), ("done", True), label)
            self.assertEqual(b["users.json"]["users"]["dave"]["email"], "dave@example.net", label)
            self.assertNotIn("home_box", b["users.json"]["users"]["dave"], label)
            self.assertIn("folio", b["shared.json"], label)
            self.assertEqual(b["gate/invites"], [self.inv + ".json"], label)
            self.assertIn("council", b["skills"], label)
            self.assertEqual(b["gecos"]["dave"], "sharedbox", label)
            self.assertEqual(a["users.json"]["users"]["dave"]["home_box"], "oakbox", label)
            self.assertEqual(a["gecos"]["dave"], "sharedbox copy from oakbox", label)
            self.assertEqual(a["gate/invites"], [], label)
            self.assertEqual(ha.get("to"), "oakbox", label)
            self.assertEqual(plan[0], ("rehome", "dave", "birchbox"), label)
        return main

    def sweep(self, hard):
        """Every kill point of the hand-over on each machine; returns {signature: (side, n)} of the half-done states."""
        seen, states, points = set(), {}, {}
        for side in ("birchbox", "oakbox"):
            n = 1
            while True:
                self.reset()
                crashed = self.killed(self.hand_over_via_job, side, n, hard)
                states.setdefault(self.signature(), (side, n))
                seen.add(self.converged(f"{'hard' if hard else 'soft'}: {side} killed before change {n}"))
                if not crashed:
                    break
                n += 1
            points[side] = n - 1
        self.assertGreater(points["birchbox"], 10, points)  # the runs really went through the changes
        self.assertGreater(points["oakbox"], 15, points)
        self.assertEqual(seen, {"birchbox", "oakbox"})  # early kills undo it, late ones finish it
        return states

    def test_a_kill_at_any_point_on_either_machine_ends_in_one_main_machine(self):
        self.hand_over_via_job()  # a clean run first
        self.assertEqual(self.converged("no kill"), "oakbox")
        self.sweep(hard=False)

    def test_a_real_kill_skips_every_finally_block_and_still_ends_in_one_main_machine(self):
        self.sweep(hard=True)

    def test_a_kill_during_recovery_is_recovered_too(self):
        # from every distinct half-done state: recovery (the syncs, the main-checks they make) killed at every point
        states = self.sweep(hard=False)
        self.assertGreater(len(states), 5, states)
        for sig, (side, n) in sorted(states.items(), key=str):
            for victim in ("birchbox", "oakbox"):
                k = 1
                while True:
                    self.reset()
                    self.killed(self.hand_over_via_job, side, n, False)
                    crashed = self.killed(lambda: self.settle(rounds=1), victim, k, False)
                    self.converged(f"{side} killed at {n}, then {victim} killed in recovery at {k}")
                    if not crashed:
                        break
                    k += 1


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
class AfterTheHandOver(TwoMachines):
    """What happens to a hand-over the old main machine didn't hear about in time."""

    def take_over_unheard(self):
        """oakbox took over; birchbox's job died before it heard (it is still pending)."""
        def deaf(cfg, to, taken, by, notes=()):
            raise Crash()
        with mock.patch.object(adm, "fed_step_down", deaf), contextlib.suppress(Crash):
            self.handover()
        self.assertTrue(self.state("birchbox").get("pending"))
        self.assertIn("BOX_ROLE=primary", self.conf("oakbox"))

    def test_the_new_machine_handed_on_meanwhile_and_the_old_one_still_steps_down(self):
        self.take_over_unheard()
        # oakbox then handed the role on to elmbox: its state is about that one now, and it is a secondary
        hs = self.state("oakbox")
        self.put(self.m["oakbox"], os.path.join("fed", "handover-state.json"),
                 {"to": "elmbox", "hid": "e" * 32, "at": int(time.time()), "done": int(time.time()), "taken": []})
        with open(self.m["oakbox"]["conf"], "a") as fh:
            fh.write("BOX_ROLE=secondary\n")
        role, st = self.finish()
        self.assertEqual(role, "secondary")   # it recognises its hand-over in oakbox's history and steps down
        self.assertFalse(self.state("birchbox").get("pending"))
        self.assertIn("took the main role", " ".join(st["log"]))
        self.assertEqual(self.get("birchbox", "users.json")["users"]["dave"]["home_box"], "oakbox")
        self.assertEqual(hs["state"], "done")

    def test_the_role_came_back_to_the_new_machine_and_the_old_one_still_steps_down(self):
        self.take_over_unheard()
        self.put(self.m["oakbox"], os.path.join("fed", "handover-state.json"),
                 {"from": "elmbox", "hid": "e" * 32, "state": "done", "switched": 1, "at": 1, "taken": []})
        self.assertEqual(self.finish()[0], "secondary")
        self.assertFalse(self.state("birchbox").get("pending"))

    def test_the_owners_t3_links_are_kept_too(self):
        """The owner isn't in the registry: nobody renewed their links, which end after a month."""
        calls = []

        def user_json(pw, args, payload=None, timeout=120):
            calls.append((pw.pw_name, args, payload))
            return answer
        answer = {"ok": True, "away": []}
        owner = mock.Mock(pw_name="ada", pw_dir="/home/ada", pw_uid=1000)
        with mock.patch.object(sb, "owner_account", lambda cfg: owner), mock.patch.object(adm, "user_json", user_json):
            self.sync("birchbox")
            self.sync("birchbox")
            first = len([1 for n, _, _ in calls if n == "ada"])
            st = self.get("birchbox", os.path.join("fed", "state.json"))
            st["linked"]["owner-list:ada"], answer["away"] = 0, ["oakbox"]
            self.put(self.m["birchbox"], os.path.join("fed", "state.json"), st)
            self.sync("birchbox")   # one machine is away
            left = self.get("birchbox", os.path.join("fed", "state.json"))["linked"]["owner-list:ada"] + adm.sbfed.LINK_EVERY - time.time()
        self.assertEqual(first, 1)
        self.assertTrue(3000 < left <= 3600, left)          # one didn't answer: again in an hour
        self.assertTrue(calls[-1][2]["note"])
        calls = [c for c in calls if c[0] == "ada"][:1]
        mine = [(a, p) for n, a, p in calls if n == "ada"]
        self.assertEqual(len(mine), 1)                      # every LINK_EVERY, not at every sync
        self.assertEqual((mine[0][0], sorted(mine[0][1]["peers"]), mine[0][1]["only_t3"], mine[0][1]["force"]),
                         (["link"], ["elmbox", "oakbox"], True, False))

    def test_a_pending_machine_asks_before_it_publishes_a_role(self):
        self.take_over_unheard()
        published, real = [], sb.write_json

        def record(path, data, *a, **kw):
            if os.path.basename(path) == "roster.json":
                published.append(json.loads(data["doc"])["role"])
            return real(path, data, *a, **kw)
        with mock.patch.object(sb, "write_json", record):
            self.sync("birchbox")   # its first sync after coming back
        self.assertEqual(published[0], "secondary")  # not "primary" first and stepping down later in the run
        self.assertEqual(self.roster_of("birchbox")["role"], "secondary")
        self.assertEqual(self.roster_of("birchbox")["handover"]["to"], "oakbox")
        self.assertNotIn("pending", self.roster_of("birchbox")["handover"])

    def test_while_pending_its_roster_says_so_and_a_third_machine_follows_only_the_new_one(self):
        self.take_over_unheard()
        self.m["oakbox"]["down"] = True   # birchbox can't reach oakbox, but a third machine reads both rosters
        self.sync("birchbox")
        rb = self.roster_of("birchbox")
        self.assertEqual((rb["role"], rb["handover"]["to"], rb["handover"]["pending"]), ("primary", "oakbox", True))
        docs = {"birchbox": rb, "oakbox": self.roster_of("oakbox")}
        self.assertEqual(f.primaries(docs, time.time()), ["oakbox"])
        plan = f.plan_accounts(docs["oakbox"], {"dave": {"uid": 2000, "status": "active", "home_box": "birchbox"}},
                               {"dave": 2000}, 2000, 2999, docs)
        self.assertNotIn(("rehome", "dave", "birchbox"), plan)  # not before birchbox says it handed over

    def test_no_record_from_a_main_machine_is_never_taken_as_never_reached(self):
        self.run_jobs = False
        self.handover()   # pending; oakbox's job never ran
        self.m["oakbox"]["jobs"].clear()
        self.put(self.m["oakbox"], os.path.join("fed", "handover-state.json"), {})
        with open(self.m["oakbox"]["conf"], "a") as fh:
            fh.write("BOX_ROLE=primary\n")    # oakbox is a main machine (set by hand) without a record of it
        role, st = self.finish(time.time() + 7200)
        self.assertEqual(role, "primary")
        self.assertTrue(self.state("birchbox").get("pending"))
        self.assertIn("a main machine without a record of this hand-over", " ".join(st["log"]))

    def test_no_answer_is_logged_as_no_answer_and_no_record_as_no_record(self):
        self.run_jobs = False
        self.handover()
        self.m["oakbox"]["jobs"].clear()
        self.m["oakbox"]["down"] = True
        _, st = self.finish(time.time() + 7200)
        self.assertIn("oakbox can't be reached", " ".join(st["log"]))
        self.m["oakbox"]["down"] = False
        self.put(self.m["oakbox"], os.path.join("fed", "handover-state.json"), {})
        _, st = self.finish()
        self.assertIn("it has no record of the request", " ".join(st["log"]))


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
class AccountsDuringAHandOver(TwoMachines):
    def pending(self):
        self.run_jobs = False
        self.handover()
        self.assertTrue(self.state("birchbox").get("pending"))

    def test_account_changes_are_refused_on_the_old_machine_while_pending(self):
        self.pending()
        with self.on("birchbox") as cfg:
            rec, err = adm.create_user(cfg, "eve", "", email="eve@example.net")
            self.assertIsNone(rec)
            self.assertIn("Try again in a few minutes", err)
            with self.assertRaises(adm.FriendError) as e:
                adm.friend_resume(cfg, "dave")
            self.assertIn("moving to oakbox", str(e.exception))
            with self.assertRaises(adm.InviteError):
                adm.invite_account(cfg, None, "x", by="ada", email="eve@example.net")
            self.assertIn("Try again", adm.friends_action(cfg, "ada", {"action": "friends-invite-cancel",
                                                                       "id": "a" * 16})["error"])
        self.assertNotIn("eve", self.get("birchbox", "users.json")["users"])

    def test_a_change_made_anyway_is_named_at_step_down(self):
        self.pending()
        users = self.get("birchbox", "users.json")
        users["users"]["dave"]["limits"] = {"MEMORY_MAX": "8G"}   # by hand, past the refusal
        self.put(self.m["birchbox"], "users.json", users)
        hs = self.state("birchbox")
        with self.on("birchbox") as cfg:
            sb.write_json(adm.HANDOVER_FILE, f.wire(adm.handover_package(cfg, "birchbox", "oakbox", hs["hid"],
                                                                         hs["at"])[0], adm.FED_KEY))
        self.jobs("oakbox")
        with self.on("birchbox") as cfg:
            st = adm.fed_state()
            self.assertEqual(adm.fed_finish_handover(cfg, st, "birchbox", time.time(), {"dave": {"uid": 2000}}),
                             "secondary")
        self.assertIn("main_handover_changed_since", self.m["birchbox"]["events"])
        with self.on("birchbox") as cfg:  # and the step-down's result names it
            hs2 = dict(self.state("birchbox"), stepping=True, pending=True, changed_since=["dave"])
            adm.save_handover_state(hs2)
            res = adm.fed_step_down(cfg, "oakbox", ["dave"], "ada")
        self.assertTrue(any("accounts changed here after oakbox took its copy" in n and "dave" in n
                            for n in res["notes"]), res["notes"])

    def test_the_undo_keeps_what_changed_meanwhile(self):
        # oakbox is killed half way through taking over; before it recovers, a friend's record arrives, a setting
        # changes, and someone makes a group server and a skill with the names the hand-over added
        self.run_jobs = False
        self.handover()
        hs = self.state("birchbox")
        with self.on("birchbox") as cfg:
            sb.write_json(adm.HANDOVER_FILE, f.wire(adm.handover_package(cfg, "birchbox", "oakbox", hs["hid"],
                                                                         hs["at"])[0], adm.FED_KEY))
        with mock.patch.object(adm, "gate_dirs", side_effect=Crash()), contextlib.suppress(Crash):
            self.jobs("oakbox")   # killed after the records, servers and skills, before the invites
        self.m["oakbox"]["running"].clear()
        self.assertEqual(self.state("oakbox")["state"], "applying")
        with self.on("oakbox"):
            with adm.account_lock():
                reg = sb.registry()
                reg["users"]["eve"] = {"uid": 2005, "status": "active", "home_box": "birchbox"}
                adm.save_registry(reg)
            sb.set_config({"DB_IDLE_STOP_HOURS": "5"})
            shared = sbshared.registry()
            shared["folio"] = dict(shared["folio"], updated_by="dave")   # dave took the name over meanwhile
            sbshared.save(shared)
            with open(os.path.join(sb.SKILLS_SHARED, "council", "SKILL.md"), "a") as fh:
                fh.write("dave's edit\n")
        with self.on("oakbox") as cfg:
            self.assertEqual(adm.handover_recover(cfg), "undone")
        o = self.get("oakbox", "users.json")["users"]
        self.assertIn("eve", o)                                   # kept
        self.assertEqual(o["dave"].get("home_box"), "birchbox")   # the take-over's change undone
        self.assertNotIn("email", o["dave"])
        self.assertIn("DB_IDLE_STOP_HOURS=5", self.conf("oakbox"))
        self.assertNotIn("BOX_ROLE=primary", self.conf("oakbox"))
        self.assertIn("folio", self.get("oakbox", "shared.json"))   # dave's now: kept
        self.assertTrue(os.path.exists(os.path.join(self.m["oakbox"]["dir"], "skills", "council")))  # edited: kept
        self.assertEqual(self.gecos("oakbox")["dave"], "sharedbox copy from birchbox")

    def test_the_undo_keeps_a_record_the_take_over_wrote_and_someone_changed_since(self):
        self.run_jobs = False
        self.handover()
        hs = self.state("birchbox")
        with self.on("birchbox") as cfg:
            sb.write_json(adm.HANDOVER_FILE, f.wire(adm.handover_package(cfg, "birchbox", "oakbox", hs["hid"],
                                                                         hs["at"])[0], adm.FED_KEY))
        with mock.patch.object(adm, "gate_dirs", side_effect=Crash()), contextlib.suppress(Crash):
            self.jobs("oakbox")   # killed after it wrote dave's full record
        self.m["oakbox"]["running"].clear()
        self.assertEqual(self.get("oakbox", "users.json")["users"]["dave"]["email"], "dave@example.net")
        with self.on("oakbox"):
            with adm.account_lock():   # dave's limits change before recovery runs
                reg = sb.registry()
                reg["users"]["dave"]["limits"] = {"MEMORY_MAX": "8G"}
                adm.save_registry(reg)
        with self.on("oakbox") as cfg:
            self.assertEqual(adm.handover_recover(cfg), "undone")
        self.assertEqual(self.get("oakbox", "users.json")["users"]["dave"]["limits"], {"MEMORY_MAX": "8G"})

    def no_system(self):
        """The calls that reach this machine's real systemd and Cloudflare, stubbed."""
        st = contextlib.ExitStack()
        for k in ("remove_dropins", "stop_everything", "kill_stragglers", "daemon_reload", "cf_access",
                  "write_dropins", "add_to_shared"):
            st.enter_context(mock.patch.object(adm, k, lambda *a, **kw: None))
        return st

    def test_suspend_and_remove_are_refused_while_pending(self):
        # done here they would be undone: oakbox has dave active, and this machine follows oakbox afterwards
        self.pending()
        with self.on("birchbox") as cfg, self.no_system():
            for fn in (adm.friend_suspend, adm.friend_remove):
                with self.assertRaises(adm.FriendError) as e:
                    fn(cfg, "dave")
                self.assertIn("moving to oakbox", str(e.exception))
        self.assertEqual(self.get("birchbox", "users.json")["users"]["dave"]["status"], "active")

    def test_a_removal_whose_copy_overlaps_a_hand_over_deletes_nothing(self):
        # the home copy runs outside the account lock; a package made meanwhile still has dave
        seen = []
        with self.on("birchbox") as cfg, self.no_system():
            real = adm.run

            def run(cmd, **kw):
                seen.append(cmd[0])
                if cmd[0] == "tar":
                    self.handover()   # the hand-over starts (and waits) while the copy runs
                    open(cmd[cmd.index("-czf") + 1], "w").close()
                return real(cmd, **kw)
            self.run_jobs = False
            with mock.patch.object(adm, "run", run), self.assertRaises(adm.FriendError) as e:
                adm.friend_remove(cfg, "dave", archive=True)
        self.assertIn("was not removed", str(e.exception))
        self.assertNotIn("userdel", seen)
        self.assertIn("dave", self.get("birchbox", "users.json")["users"])
        self.assertEqual(os.listdir(os.path.join(self.m["birchbox"]["dir"], "archive")), [])

    def test_step_down_notes_are_kept_when_a_sync_steps_down(self):
        self.pending()
        users = self.get("birchbox", "users.json")
        users["users"]["dave"]["limits"] = {"MEMORY_MAX": "8G"}   # by hand, past the refusal
        self.put(self.m["birchbox"], "users.json", users)
        hs = self.state("birchbox")
        with self.on("birchbox") as cfg:
            sb.write_json(adm.HANDOVER_FILE, f.wire(adm.handover_package(cfg, "birchbox", "oakbox", hs["hid"],
                                                                         hs["at"])[0], adm.FED_KEY))
        self.jobs("oakbox")
        self.sync("birchbox")   # the step-down happens inside fed-sync: nobody reads its result
        log = " ".join(self.get("birchbox", os.path.join("fed", "state.json"))["log"])
        self.assertIn("accounts changed here after oakbox took its copy (check them on oakbox): dave", log)
        with self.on("birchbox") as cfg:
            self.assertIn("dave", adm.machines_overview(cfg)["notes"])

    def test_a_long_wait_names_the_forced_way_out_for_a_lockout(self):
        self.pending()
        hs = self.state("birchbox")
        self.put(self.m["birchbox"], os.path.join("fed", "handover-state.json"),
                 dict(hs, started=hs["started"] - 3600))
        with self.on("birchbox") as cfg, self.no_system():
            with self.assertRaises(adm.FriendError) as e:
                adm.friend_suspend(cfg, "dave")
            _, err = adm.create_user(cfg, "eve", "", email="eve@example.net")
        self.assertIn("box machines main oakbox --abandon --force", str(e.exception))
        self.assertIn("has to be redone on oakbox", str(e.exception))
        self.assertNotIn("--force", err)   # only for locking someone out

    def test_an_invite_minted_while_the_package_is_built_is_refused(self):
        removed = []
        inv = os.path.join(self.m["birchbox"]["dir"], "gate", "invites")
        before = sorted(os.listdir(inv))

        def cf_access(cfg, add=(), remove=(), quiet=False):
            if add:
                self.run_jobs = False
                self.handover()   # the hand-over starts while Cloudflare is asked
            removed.extend(remove)
        with self.on("birchbox") as cfg, mock.patch.object(sb, "public_url", lambda c: "https://example.net"), \
                mock.patch.object(adm, "cf_access", cf_access), self.assertRaises(adm.InviteError) as e:
            adm.public_invite(cfg, None, "x", by="ada", email="eve@example.net")
        self.assertIn("moving to oakbox", str(e.exception))
        self.assertEqual(sorted(os.listdir(inv)), before)   # nothing minted that the package doesn't have
        self.assertEqual(removed, ["eve@example.net"])   # off the allow list again

    def test_an_aborted_removal_keeps_a_suspended_account_out(self):
        users = self.get("birchbox", "users.json")
        users["users"]["dave"]["status"] = "suspended"
        self.put(self.m["birchbox"], "users.json", users)
        seen = []
        with self.on("birchbox") as cfg, self.no_system():
            real = adm.run

            def run(cmd, **kw):
                seen.append(" ".join(cmd))
                if cmd[0] == "tar":
                    self.handover()
                    open(cmd[cmd.index("-czf") + 1], "w").close()
                return real(cmd, **kw)
            self.run_jobs = False
            with mock.patch.object(adm, "run", run), self.assertRaises(adm.FriendError):
                adm.friend_remove(cfg, "dave", archive=True)
        self.assertFalse(any(c.startswith("gpasswd -a dave") for c in seen), seen)

    def test_a_long_wait_says_what_to_do(self):
        self.pending()
        hs = self.state("birchbox")
        self.put(self.m["birchbox"], os.path.join("fed", "handover-state.json"),
                 dict(hs, started=hs["started"] - 3600))
        with self.on("birchbox") as cfg:
            _, err = adm.create_user(cfg, "eve", "", email="eve@example.net")
        self.assertIn("box machines main --abandon", err)
        self.assertNotIn("few minutes", err)

    def test_limits_are_refused_while_pending(self):
        self.pending()
        a = type("A", (), {"user": "dave", "settings": ["MEMORY_MAX=8G"]})()
        with self.on("birchbox") as cfg, contextlib.redirect_stderr(io.StringIO()), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            adm.cmd_limits(cfg, a)
        self.assertNotIn("MEMORY_MAX", self.get("birchbox", "users.json")["users"]["dave"].get("limits") or {})

    def test_a_first_visit_clearing_welcome_isnt_an_account_change(self):
        users = self.get("birchbox", "users.json")
        users["users"]["dave"]["welcome"] = True
        self.put(self.m["birchbox"], "users.json", users)
        self.pending()
        with self.on("birchbox"), adm.account_lock():   # the portal on dave's first visit
            reg = sb.registry()
            reg["users"]["dave"].pop("welcome")
            adm.save_registry(reg)
        hs = self.state("birchbox")
        with self.on("birchbox") as cfg:   # oakbox's job runs late (it fetched the package in time)
            sb.write_json(adm.HANDOVER_FILE, f.wire(adm.handover_package(cfg, "birchbox", "oakbox", hs["hid"],
                                                                         hs["at"])[0], adm.FED_KEY))
        self.jobs("oakbox")
        role, _st = self.finish()
        self.assertEqual(role, "secondary")
        self.assertNotIn("main_handover_changed_since", self.m["birchbox"]["events"])

    def test_an_invite_writes_its_whole_record_under_the_account_lock(self):
        held, real = [], adm.save_registry

        def save(reg):
            held.append(getattr(adm._account_held, "depth", 0) > 0)
            return real(reg)
        def create_user(cfg, name, key, login=None, email=None):
            with adm.account_lock():
                reg = sb.registry()
                reg["users"][name] = {"uid": 2005, "status": "active", "email": email}
                adm.save_registry(reg)
            return reg["users"][name], None
        with self.on("birchbox") as cfg, mock.patch.object(sb, "public_url", lambda c: "https://example.net"), \
                mock.patch.object(adm, "create_user", create_user), \
                mock.patch.object(adm, "cf_mode", lambda c: True), \
                mock.patch.object(adm, "cf_access", lambda *a, **kw: None), \
                mock.patch.object(adm, "save_registry", save):
            adm.invite_account(cfg, None, "x", by="ada", email="eve@example.net", username="eve")
        self.assertTrue(self.get("birchbox", "users.json")["users"]["eve"].get("welcome"))
        self.assertGreaterEqual(len(held), 2)
        self.assertTrue(all(held), held)   # the account and its welcome mark: one read-modify-write

    def test_removal_copies_the_home_outside_the_account_lock(self):  # and deletes it under the lock
        seen = {}
        with self.on("birchbox") as cfg, self.no_system():
            real = adm.run

            def run(cmd, **kw):
                if cmd[0] in ("tar", "userdel"):
                    seen[cmd[0]] = getattr(adm._account_held, "depth", 0)
                return real(cmd, **kw)
            with mock.patch.object(adm, "run", run):
                self.assertTrue(adm.friend_remove(cfg, "dave", archive=True)["ok"])
        self.assertEqual(seen, {"tar": 0, "userdel": 1})   # the copy doesn't hold sign-ups up; the deletion is checked
        self.assertNotIn("dave", self.get("birchbox", "users.json")["users"])

    def test_the_undo_removes_what_is_still_the_hand_overs(self):
        self.run_jobs = False
        self.handover()
        hs = self.state("birchbox")
        with self.on("birchbox") as cfg:
            sb.write_json(adm.HANDOVER_FILE, f.wire(adm.handover_package(cfg, "birchbox", "oakbox", hs["hid"],
                                                                         hs["at"])[0], adm.FED_KEY))
        real = adm.save_handover_state

        def no_done(hs):  # killed after every change, just before "done" is recorded
            if hs.get("state") == "done":
                raise Crash()
            real(hs)
        with mock.patch.object(adm, "save_handover_state", no_done), contextlib.suppress(Crash):
            self.jobs("oakbox")
        self.m["oakbox"]["running"].clear()
        self.assertEqual(self.state("oakbox")["state"], "applying")
        with self.on("oakbox") as cfg:
            self.assertEqual(adm.handover_recover(cfg), "undone")
        d = self.m["oakbox"]["dir"]
        self.assertFalse(os.path.exists(os.path.join(d, "shared.json")) and
                         "folio" in self.get("oakbox", "shared.json"))
        self.assertEqual(os.listdir(os.path.join(d, "systemd")), [])
        self.assertFalse(os.path.exists(os.path.join(d, "skills", "council")))
        self.assertEqual(os.listdir(os.path.join(d, "gate", "invites")), [])
        self.assertEqual(self.gecos("oakbox")["dave"], "sharedbox copy from birchbox")

    def test_recovery_waits_for_a_sign_up_that_holds_the_account_records(self):
        # a sign-up (read-modify-write of users.json under the account lock) runs while oakbox recovers
        self.run_jobs = False
        self.handover()
        hs = self.state("birchbox")
        with self.on("birchbox") as cfg:
            sb.write_json(adm.HANDOVER_FILE, f.wire(adm.handover_package(cfg, "birchbox", "oakbox", hs["hid"],
                                                                         hs["at"])[0], adm.FED_KEY))
        with mock.patch.object(adm, "gate_dirs", side_effect=Crash()), contextlib.suppress(Crash):
            self.jobs("oakbox")
        self.m["oakbox"]["running"].clear()
        read, go, out = threading.Event(), threading.Event(), {}
        with self.on("oakbox") as cfg:
            def sign_up():
                with adm.account_lock():
                    reg = sb.registry()
                    read.set()
                    go.wait(5)
                    reg["users"]["eve"] = {"uid": 2005, "status": "active"}
                    adm.save_registry(reg)

            def recover():
                read.wait(5)
                out["r"] = adm.handover_recover(cfg)
            t1, t2 = threading.Thread(target=sign_up), threading.Thread(target=recover)
            t1.start()
            t2.start()
            read.wait(5)
            time.sleep(0.2)
            self.assertNotIn("r", out)   # recovery waits for the account records
            go.set()
            t1.join(10)
            t2.join(10)
        self.assertEqual(out["r"], "undone")
        o = self.get("oakbox", "users.json")["users"]
        self.assertIn("eve", o)
        self.assertEqual(o["dave"].get("home_box"), "birchbox")


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
class Abandon(TwoMachines):
    def pending_and_gone(self):
        self.run_jobs = False
        self.handover()
        self.m["oakbox"]["jobs"].clear()
        self.m["oakbox"]["down"] = True

    def abandon(self, force=False, name="oakbox"):
        with self.on("birchbox") as cfg:
            return adm.machines_action(cfg, "ada", {"op": "abandon", **({"force": True, "box": name} if force else {})})

    def not_ready(self):
        with self.on("birchbox") as cfg:
            return adm.handover_not_ready(cfg, "birchbox", "oakbox")

    def set_roster(self, **kw):
        st = self.get("birchbox", os.path.join("fed", "state.json"))
        st["docs"]["oakbox"] = dict(st["docs"]["oakbox"], **kw)
        self.put(self.m["birchbox"], os.path.join("fed", "state.json"), st)

    def offer_package(self):
        """The package as birchbox served it while it waited (oakbox's job fetched it then)."""
        hs = self.state("birchbox")
        with self.on("birchbox") as cfg:
            sb.write_json(adm.HANDOVER_FILE, f.wire(adm.handover_package(cfg, "birchbox", "oakbox", hs["hid"],
                                                                         hs["at"])[0], adm.FED_KEY))

    def role(self, name):
        return f.role(REAL_LOAD(self.m[name]["conf"]))

    def watched(self):
        with self.on("birchbox"):
            return adm.handover_abandoned()

    def test_refused_while_the_new_machine_answers_with_the_hand_over(self):
        self.run_jobs = False
        self.handover()
        self.assertIn("may have taken over", self.abandon()["error"])
        self.assertTrue(self.state("birchbox").get("pending"))

    def test_refused_while_a_roster_shows_the_new_machine_as_main(self):
        self.pending_and_gone()
        self.set_roster(role="primary", ts=int(time.time()) - 3600)
        for force in (False, True):
            self.assertIn("last roster shows it as a main machine", self.abandon(force)["error"])
        self.assertTrue(self.state("birchbox").get("pending"))

    def test_the_new_machine_took_over_while_the_link_was_down(self):
        # oakbox accepted the take-main and took over; the link dropped before birchbox heard it, and birchbox's
        # roster of oakbox is from before the hand-over (a secondary)
        self.run_jobs = False
        self.handover()
        self.assertTrue(self.state("birchbox").get("accepted"))
        self.offer_package()
        self.jobs("oakbox")
        self.assertEqual(self.role("oakbox"), "primary")
        self.m["oakbox"]["down"] = True
        self.assertEqual(self.get("birchbox", os.path.join("fed", "state.json"))["docs"]["oakbox"]["role"],
                         "secondary")
        res = self.abandon()
        self.assertIn("it was asked to take over", res["error"])   # (a): its own word is needed
        self.assertNotIn("--force", res["error"])   # the plain refusal doesn't push anyone to force it
        self.assertTrue(self.state("birchbox").get("pending"))
        self.assertIn("Name the machine", self.abandon(force=True, name="elmbox")["error"])
        res = self.abandon(force=True)   # the owner is sure it is gone for good
        self.assertTrue(res["ok"], res)
        self.assertIn("oakbox hasn't answered", self.not_ready())   # no second hand-over while it may be main
        with self.on("birchbox"), adm.account_lock():   # a change made here meanwhile
            reg = sb.registry()
            reg["users"]["dave"]["limits"] = {"MEMORY_MAX": "8G"}
            adm.save_registry(reg)
        self.assertIsNone(adm.roster_handover(self.state("birchbox")))   # rosters stop saying "handed over"
        self.sync("birchbox")
        self.assertFalse(self.roster_of("birchbox").get("handover"))
        self.assertEqual(len(self.watched()), 1)   # (c): still watched for
        self.m["oakbox"]["down"] = False   # the link comes back: oakbox is the main machine
        self.sync("birchbox")
        self.assertEqual(self.role("birchbox"), "secondary")
        self.assertIn("took the main role after all", " ".join(self.get("birchbox", os.path.join(
            "fed", "state.json"))["log"]))
        self.assertIn("main_handover_abandoned_but_taken", " ".join(map(str, self.m["birchbox"]["events"])))
        self.assertEqual(self.watched(), [])
        with self.on("birchbox") as cfg:   # loud: box machines names what has to be redone on oakbox
            notes = adm.machines_overview(cfg)["notes"]
        self.assertIn("accounts changed here after oakbox took its copy", notes)
        self.assertIn("dave", notes)
        docs = {"birchbox": self.roster_of("birchbox"), "oakbox": self.roster_of("oakbox")}
        self.assertEqual(f.primaries(docs, time.time()), ["oakbox"])   # one main machine again
        self.assertEqual(self.get("birchbox", "users.json")["users"]["dave"]["home_box"], "oakbox")

    def test_a_roster_from_before_the_hand_over_proves_nothing(self):
        real = adm.power_ask

        def lost(cfg, to, op, *a, **kw):
            if op == "take-main":
                raise Crash()
            return real(cfg, to, op, *a, **kw)
        with mock.patch.object(adm, "power_ask", lost), contextlib.suppress(Crash):
            self.handover()
        hs = {k: v for k, v in self.state("birchbox").items() if k not in ("asked", "accepted")}
        self.put(self.m["birchbox"], os.path.join("fed", "handover-state.json"), hs)  # killed just before asking
        self.m["oakbox"]["down"] = True
        self.set_roster(ts=int(hs["started"]) - 60)   # (b): a secondary, but from before the hand-over
        self.assertIn("nothing from it arrived since the hand-over started", self.abandon()["error"])
        self.assertTrue(self.state("birchbox").get("pending"))
        self.set_roster(ts=int(hs["started"]) + 60)   # a secondary without it, after the start
        res = self.abandon()
        self.assertTrue(res["ok"], res)
        self.assertFalse(self.state("birchbox").get("pending"))

    def test_given_up_when_the_new_machine_is_gone_for_good(self):
        self.pending_and_gone()
        self.set_roster(ts=int(time.time()) - 30 * 86400)   # a month ago
        self.assertIn("asked to take over", self.abandon()["error"])
        res = self.abandon(force=True)
        self.assertTrue(res["ok"], res)
        self.assertFalse(self.state("birchbox").get("pending"))
        self.assertIn("No hand-over is waiting", self.abandon()["error"])
        self.assertIn("hasn't answered", self.not_ready())   # still asked at every sync
        self.assertTrue(self.abandon(force=True)["ok"])   # forced again, naming it: no longer asked
        self.assertEqual(self.watched(), [])
        self.assertEqual(self.not_ready(), "")   # it can hand over again

    def test_a_given_up_hand_over_the_new_machine_never_took_is_forgotten(self):
        self.pending_and_gone()
        self.assertTrue(self.abandon(force=True)["ok"])
        self.put(self.m["oakbox"], os.path.join("fed", "handover-state.json"), {})   # it never got the request
        self.m["oakbox"]["down"] = False
        self.sync("birchbox")
        self.assertEqual(self.watched(), [])
        self.assertEqual(self.role("birchbox"), "primary")

    def test_box_command(self):
        box = sbtestenv.load_box()
        sent = []

        def run(argv):
            a = box.build_parser().parse_args(argv)
            with mock.patch.object(box.sb, "admin_users", lambda cfg: [box.ME.pw_name]), \
                    mock.patch.object(box, "admin_request", lambda req, wait: sent.append(req) or
                                      {"ok": True, "message": "given up"}), \
                    mock.patch.object(box.sys.stdin, "isatty", lambda: False), contextlib.redirect_stdout(io.StringIO()):
                a.fn(a)
        run(["machines", "main", "--abandon"])
        for argv, why in ((["machines", "main", "--abandon", "--force"], "usage"),
                          (["machines", "main", "oakbox", "--abandon", "--force"], "redone on oakbox")):
            with self.assertRaises(SystemExit) as e:   # forced: the name, and a yes to what it costs
                run(argv)
            self.assertIn(why, str(e.exception.code))
        run(["machines", "main", "oakbox", "--abandon", "--force", "--yes"])
        self.assertEqual([r for r in sent if r.get("op") != "list"],
                         [{"action": "machines", "op": "abandon"},
                          {"action": "machines", "op": "abandon", "force": True, "box": "oakbox"}])

    def test_box_says_what_stopping_to_ask_costs(self):
        box = sbtestenv.load_box()
        a = box.build_parser().parse_args(["machines", "main", "oakbox", "--abandon", "--force"])
        with mock.patch.object(box.sb, "admin_users", lambda cfg: [box.ME.pw_name]), \
                mock.patch.object(box, "admin_request", lambda req, wait: {"ok": True, "watched": ["oakbox"],
                                                                           "waiting": ""}), \
                mock.patch.object(box.sys.stdin, "isatty", lambda: False), self.assertRaises(SystemExit) as e:
            a.fn(a)
        self.assertIn("two machines will say they are the main one", str(e.exception.code))
        self.assertIn("nothing fixes it automatically", str(e.exception.code))

    def test_stopping_to_ask_is_refused_while_the_machine_answers_or_took_over(self):
        self.pending_and_gone()
        self.assertTrue(self.abandon(force=True)["ok"])
        self.m["oakbox"]["down"] = False   # back and reachable: the next sync settles it with its answer
        self.assertIn("next sync settles it", self.abandon(force=True)["error"])
        self.m["oakbox"]["down"] = True
        self.set_roster(role="primary", ts=int(time.time()))   # can't be reached, but its roster says it is main
        self.assertIn("next sync settles it", self.abandon(force=True)["error"])
        self.assertEqual(len(self.watched()), 1)
        self.set_roster(role="secondary")
        self.assertTrue(self.abandon(force=True)["ok"])   # only while it can't be asked and shows nothing
        self.assertEqual(self.watched(), [])

    def test_the_answer_to_take_main_was_lost(self):
        # take-main reached oakbox (it is taking over) but its answer never came back; oakbox can't be reached now
        # and the roster birchbox has of it, from after the start, still says secondary
        self.run_jobs = False
        real = adm.power_ask

        def lost(cfg, to, op, *a, **kw):
            res = real(cfg, to, op, *a, **kw)
            return {"ok": False, "error": "timed out"} if op == "take-main" else res
        with mock.patch.object(adm, "power_ask", lost):
            self.handover()
        self.assertEqual(self.state("oakbox")["state"], "taking")
        hs = self.state("birchbox")
        self.assertTrue(hs.get("asked") and not hs.get("accepted"))
        self.m["oakbox"]["down"] = True
        self.set_roster(ts=int(hs["started"]) + 60)
        self.assertIn("it was asked to take over", self.abandon()["error"])
        self.assertTrue(self.state("birchbox").get("pending"))

    def test_a_machine_that_moved_on_keeps_asking(self):
        self.pending_and_gone()
        self.assertTrue(self.abandon(force=True)["ok"])
        with open(self.m["birchbox"]["conf"], "a") as fh:
            fh.write("BOX_ROLE=secondary\n")   # set back by hand meanwhile
        st = self.get("birchbox", os.path.join("fed", "state.json"))
        hs = self.watched()[0]
        st["docs"]["oakbox"] = dict(st["docs"]["oakbox"], role="primary", ts=int(time.time()),
                                    handover={"from": "birchbox", "id": f.public_id(hs["hid"]), "at": hs["at"]})
        with self.on("birchbox") as cfg:   # oakbox's roster says it took it; this machine can't step down any more
            adm.fed_watch_abandoned(cfg, st, "birchbox", time.time(), {"dave": {"uid": 2000}})
        self.assertEqual(len(self.watched()), 1)   # kept until it can be settled, not dropped
        self.assertIn("isn't the main one any more", " ".join(st["log"]))


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
class StuckOrSlowJobs(TwoMachines):
    def test_a_live_job_is_never_failed_and_blocks_a_new_take_over(self):
        self.run_jobs = False
        self.handover()   # oakbox's job is queued (alive), not run
        hs = self.state("oakbox")
        self.put(self.m["oakbox"], os.path.join("fed", "handover-state.json"),
                 dict(hs, started=hs["started"] - 3 * f.HANDOVER_TTL))  # long ago, still running (stuck)
        role, st = self.finish(time.time() + 7200)
        self.assertEqual(role, "primary")
        self.assertTrue(self.state("birchbox").get("pending"))   # never dropped while oakbox's job lives
        self.assertEqual(self.state("oakbox")["state"], "taking")
        with self.on("birchbox") as cfg:  # a second take-main (another id) is refused while it lives
            r = adm.power_ask(cfg, "oakbox", "take-main", {"id": "f" * 32}, "ada")
        self.assertTrue(r.get("refused"))
        self.assertIn("taking over from birchbox already", r["error"])
        self.assertEqual(self.state("oakbox")["hid"], hs["hid"])

    def test_a_job_never_writes_over_another_hand_overs_state(self):
        self.run_jobs = False
        self.handover()
        other = dict(self.state("oakbox"), hid="e" * 32, state="failed")
        self.put(self.m["oakbox"], os.path.join("fed", "handover-state.json"), other)
        self.jobs("oakbox")
        self.assertEqual(self.state("oakbox"), other)

    def test_box_machines_main_runs_as_a_job_and_box_follows_it(self):
        with self.on("birchbox") as cfg:
            res = adm.machines_action(cfg, "ada", {"op": "main", "box": "oakbox"})
            self.assertEqual(set(res), {"ok", "running", "run"})
            self.assertEqual(adm.machines_action(cfg, "ada", {"op": "main-status", "run": res["run"]}),
                             {"ok": True, "running": True})
            again = adm.machines_action(cfg, "ada", {"op": "main", "box": "oakbox"})
            self.assertIn("running already", again["error"])
        self.assertEqual(self.state("oakbox"), {})  # the admin daemon only started the job: nothing asked yet
        self.jobs("birchbox")
        with self.on("birchbox") as cfg:
            st = adm.machines_action(cfg, "ada", {"op": "main-status", "run": res["run"]})
            self.assertTrue(st["ok"] and st["finished"], st)
            self.assertIn("oakbox is the main machine now", st["message"])
            self.assertIn("isn't known", adm.machines_action(cfg, "ada", {"op": "main-status", "run": "x"})["error"])

    def test_a_run_left_running_by_a_reboot_is_cleared(self):
        with self.on("birchbox") as cfg:
            adm.machines_main_start(cfg, "ada", "oakbox", False)
        self.m["birchbox"]["jobs"].clear()   # the reboot: the job is gone
        with self.on("birchbox") as cfg, mock.patch.object(adm, "JOB_GRACE_S", 0):
            adm.handover_recover(cfg)
            run = adm.handover_run()
        self.assertEqual(run["state"], "finished")
        self.assertIn("stopped before it finished", run["result"]["error"])

    def test_a_dropped_hand_over_removes_the_package(self):
        self.run_jobs = False
        self.handover()
        with self.on("birchbox"):
            sb.write_json(adm.HANDOVER_FILE, {"doc": "{}", "sig": "x"})  # left behind by a kill
        self.m["oakbox"]["jobs"] = []   # oakbox's job died before it began
        self.put(self.m["oakbox"], os.path.join("fed", "handover-state.json"),
                 dict(self.state("oakbox"), started=int(time.time()) - 3600))
        self.finish()
        self.assertFalse(self.state("birchbox").get("pending"))
        self.assertFalse(os.path.exists(os.path.join(self.m["birchbox"]["dir"], "fed", "handover.json")))

    def test_skill_files_that_arent_text_are_named(self):
        with open(os.path.join(self.m["birchbox"]["dir"], "skills", "council", "logo.png"), "wb") as fh:
            fh.write(b"\x89PNG\xff\xfe")
        res = self.handover()
        self.assertTrue(res["ok"], res)
        self.assertTrue(any("council/logo.png" in n for n in res["notes"]), res["notes"])

    def test_done_but_not_switched_is_finished_not_undone(self):
        with mock.patch.object(adm, "take_switch", side_effect=Crash()), contextlib.suppress(Crash):
            res = self.handover()   # oakbox recorded done, then was killed before switching its role
            self.assertTrue(res.get("unconfirmed"), res)   # main-check says "applying" until it switched
        self.assertNotIn("BOX_ROLE=primary", self.conf("oakbox"))
        with self.on("oakbox") as cfg:
            self.assertEqual(adm.handover_recover(cfg), "switched")
        self.assertIn("BOX_ROLE=primary", self.conf("oakbox"))
        self.assertEqual(self.finish()[0], "secondary")

    def test_old_backups_are_pruned(self):
        fed = os.path.join(self.m["birchbox"]["dir"], "fed")
        for i in range(8):
            os.makedirs(os.path.join(fed, f"handover-backup-2026010{i}-000000-x"))
            os.utime(os.path.join(fed, f"handover-backup-2026010{i}-000000-x"), (i, i))
        with self.on("birchbox"):
            adm.handover_backup("y")
        left = sorted(n for n in os.listdir(fed) if n.startswith("handover-backup-"))
        self.assertEqual(len(left), adm.BACKUPS_KEEP)
        self.assertTrue(any(n.endswith("-y") for n in left))



class FedInit(unittest.TestCase):
    def test_a_hostname_that_isnt_a_machine_name_doesnt_stop_the_installer(self):
        """install.sh runs fed-init under set -e: a 35-character hostname or one with "_" stopped it half way."""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        with mock.patch.object(adm, "FED_KEY", os.path.join(d, "etc", "box_key")), \
                mock.patch.object(adm, "FED_SIGNERS", os.path.join(d, "etc", "signers")), \
                mock.patch.object(adm.sbfed, "FED_ETC", os.path.join(d, "etc")), \
                mock.patch.object(adm.sb, "STATE_DIR", d), \
                mock.patch.object(adm, "fed_me", lambda cfg: "lab_box-with-a-very-long-name-indeed"):
            adm.fed_init({}, object())          # no SystemExit
            self.assertTrue(os.path.exists(os.path.join(d, "fed", "box_key.pub")))

if __name__ == "__main__":
    unittest.main()
