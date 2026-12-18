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
import shutil
import subprocess
import sys
import tempfile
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

NOW = 1_800_000_000


def load(name, rel):
    loader = importlib.machinery.SourceFileLoader(name, os.path.join(ROOT, "lib", rel))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


adm = load("sbadmin_handover", "sharedbox-admin")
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
    """fed-sync's step 3: a secondary follows the one main machine; with two it follows neither and says so."""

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
        hs = {"to": "oakbox", "at": NOW, "hid": HID}
        h = adm.roster_handover(hs)
        self.assertEqual(h["id"], f.public_id(HID))
        self.assertNotEqual(h["id"], HID)
        self.assertIsNone(adm.roster_handover(dict(hs, pending=True)))       # nothing while it runs
        self.assertIsNone(adm.roster_handover({"from": "x", "hid": HID, "at": NOW, "state": "taking"}))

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
                mock.patch.object(adm, "own_connector_ids", lambda: set(own)), \
                contextlib.redirect_stderr(io.StringIO()):
            return adm.public_guard(cfg)

    def test_cloudflares_answer_wins(self):
        now = int(time.time())
        docs = {"oakbox": roster("oakbox", "primary", ts=now, public="tun1")}
        self.assertEqual(self.guard(docs, conns=[]), "")  # the roster says so, Cloudflare sees no connector
        self.assertIn("running connector", self.guard({}, conns=[{"id": "c9", "origin_ips": ["198.51.100.1"]}]))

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
        self.assertLess(i, text.index("do_ systemctl enable sharedbox-cloudflared.service"))
        self.assertIn("--take-over-public-site) TAKE_OVER=(--take-over)", text)
        refused = text[text.index("not started on this machine because another machine runs it"):]
        self.assertLess(refused.index("disable --now sharedbox-cloudflared.service"), refused.index("\nelif"))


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


def load_box():
    argv, sys.argv = sys.argv, ["box"]
    try:
        return load("box_handover", "box")
    finally:
        sys.argv = argv


class MachinesCommand(unittest.TestCase):
    def test_parses_and_asks_first(self):
        box = load_box()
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
        box = load_box()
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
        box = load_box()
        a = box.build_parser().parse_args(["machines", "main", "oakbox", "--yes"])
        with mock.patch.object(box.sb, "admin_users", lambda cfg: []):
            with self.assertRaises(SystemExit) as e:
                a.fn(a)
        self.assertIn("only the owner", str(e.exception))


class CrashFixerOnlyOnTheMainMachine(unittest.TestCase):
    def test_secondary_never_fixes(self):
        box = load_box()
        with mock.patch.dict(box.CFG, {"BOX_ROLE": "secondary"}), \
                mock.patch.object(box, "crash_t3", side_effect=AssertionError("asked T3")):
            self.assertEqual(box.crash_tick(NOW)["fixer"], False)


def load_web():
    argv, sys.argv = sys.argv, ["sharedbox-web"]
    try:
        return load("sbweb_handover", "sharedbox-web")
    finally:
        sys.argv = argv


WEB = load_web()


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
                            "running": set(), "gecos": {}}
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
                  mock.patch.object(sbshared, "ensure_base", lambda cfg: False),
                  mock.patch.object(sbshared, "_sctl", lambda *a: (True, "")),
                  mock.patch.object(sbshared, "listening_ports", lambda: set()),
                  mock.patch.object(sbpower, "post", self.post),
                  mock.patch.object(f, "fetch_handover", self.fetch),
                  mock.patch.object(sb, "log_event", lambda kind, user=None, **kw: self.here()["events"].append(kind))):
            p.start()
            self.addCleanup(p.stop)
        self.cur = []
        self.run_jobs = True
        # birchbox: the main machine with two friends (one suspended, never copied), a group server, a skill, an invite
        b, o = self.m["birchbox"], self.m["oakbox"]
        b["passwd"] = {"dave": 2000, "kai": 2001}
        o["passwd"] = {"dave": 2000}
        b["gecos"] = {"dave": "sharedbox", "kai": "sharedbox"}
        o["gecos"] = {"dave": "sharedbox copy from birchbox"}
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

    def state(self, name):
        try:
            return self.get(name, os.path.join("fed", "handover-state.json"))
        except FileNotFoundError:
            return {}

    def fake_run(self, m):
        def run(cmd, check=True, **kw):
            m["events"].append(" ".join(cmd))
            if cmd[0] == "systemd-run":
                m["jobs"].append((cmd[cmd.index("--unit") + 1], cmd[-1]))
            if cmd[:2] == ["usermod", "-c"]:
                m["gecos"][cmd[3]] = cmd[2]
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        return run

    @contextlib.contextmanager
    def on(self, name):
        """Run as machine `name`: its paths, key, config and accounts."""
        m, d = self.m[name], self.m[name]["dir"]
        cfg = REAL_LOAD(m["conf"])
        pw = lambda n, uid: type("P", (), {"pw_name": n, "pw_uid": uid, "pw_gecos": m["gecos"].get(n, "")})()  # noqa: E731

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
            "POWER_NONCES": os.path.join(d, "fed", "nonces.json"), "fed_me": lambda c: name,
            "run": self.fake_run(m), "installed_commit": lambda: m.get("commit", "abc123")}.items()]
        patches += [mock.patch.object(sbshared, "LOCK", os.path.join(d, ".shared.lock")),
                    mock.patch.object(sbshared, "SYSTEMD_DIR", os.path.join(d, "systemd")),
                    mock.patch.object(adm.pwd, "getpwall", lambda: [pw(n, v) for n, v in m["passwd"].items()]),
                    mock.patch.object(adm.pwd, "getpwnam", getpwnam)]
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
        with mock.patch.object(WEB, "HANDOVER_FILE", os.path.join(self.m[frm]["dir"], "fed", "handover.json")), \
                mock.patch.dict(WEB.CFG, {"BOXES": self.BOXES}):
            body = WEB.handover_body(self.IPS[self.cur[-1]], hid)
        return (json.loads(body), "") if body else (None, "nothing offered (the hand-over ended?)")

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
        self.assertIn("move the public site, email and Telegram settings to oakbox now", res["message"])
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
        self.assertIsNone(adm.roster_handover(self.state("birchbox")))  # nothing published while it runs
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
        with mock.patch.object(WEB, "HANDOVER_FILE", path), mock.patch.dict(WEB.CFG, {"BOXES": self.BOXES}):
            self.assertIsNotNone(WEB.handover_body("100.64.0.2", HID))
            self.assertIsNotNone(WEB.handover_body("::ffff:100.64.0.2", HID))
            # any account on oakbox shares its address: without the id it gets nothing
            self.assertIsNone(WEB.handover_body("100.64.0.2", ""))
            self.assertIsNone(WEB.handover_body("100.64.0.2", "f" * 32))
            self.assertIsNone(WEB.handover_body("100.64.0.2", f.public_id(HID)))   # the roster's form isn't it
            self.assertIsNone(WEB.handover_body("100.64.0.3", HID))
            self.assertIsNone(WEB.handover_body("127.0.0.1", HID))
            os.unlink(path)
            self.assertIsNone(WEB.handover_body("100.64.0.2", HID))

@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
class CrashSafety(TwoMachines):
    """A machine killed before any one of its durable writes during a hand-over, at every such point on birchbox and
    on oakbox: after both come back and sync, exactly one is the main machine, nothing is left pending, and each
    machine's files match that outcome (all of the hand-over, or none of it)."""

    WRITES = ((sb, "write_json"), (sb, "set_config"), (adm, "set_comment"), (adm, "gate_delete"),
              (adm, "share_skill"), (adm, "handover_backup"), (adm, "handover_restore"), (adm, "fed_resign_roster"),
              (sbshared, "_write"),
              (sbshared, "_write_dropin"))

    def setUp(self):
        super().setUp()
        self.arm, self.count = None, 0
        for mod, name in self.WRITES:
            p = mock.patch.object(mod, name, self.counted(getattr(mod, name)))
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(adm, "JOB_GRACE_S", 0)
        p.start()
        self.addCleanup(p.stop)
        self.snap = os.path.join(tempfile.mkdtemp(prefix="sbhandover-snap-"), "s")
        self.addCleanup(shutil.rmtree, os.path.dirname(self.snap), True)
        shutil.copytree(self.tmp, self.snap)
        self.gecos0 = {n: dict(m["gecos"]) for n, m in self.m.items()}
        self.before = {n: self.files(n) for n in self.m}

    def counted(self, fn):
        def write(*a, **kw):
            if self.arm and self.cur and self.cur[-1] == self.arm[0]:
                self.count += 1
                if self.count == self.arm[1]:
                    self.arm = None
                    raise Crash()
            return fn(*a, **kw)
        return write

    def reset(self):
        shutil.rmtree(self.tmp)
        shutil.copytree(self.snap, self.tmp)
        for n, m in self.m.items():
            m.update(events=[], jobs=[], running=set(), gecos=dict(self.gecos0[n]))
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
                out[rel] = None
        out["role"] = f.role(REAL_LOAD(self.m[name]["conf"]))
        for sub in ("gate/invites", "skills", "systemd"):
            out[sub] = sorted(os.path.relpath(os.path.join(r, x), os.path.join(d, sub))
                              for r, ds, fs in os.walk(os.path.join(d, sub)) for x in ds + fs)
        out["gecos"] = dict(self.m[name]["gecos"])
        return out

    def hand_over_via_job(self):
        """What box machines main does: start the job, which runs at once (and may be killed)."""
        try:
            with self.on("birchbox") as cfg:
                res = adm.machines_main_start(cfg, "ada", "oakbox", False)
        except Crash:  # before the job started: box gets no answer and nothing ran
            return None
        self.assertTrue(res.get("running"), res)
        try:
            self.jobs("birchbox")
        except Crash:
            self.m["birchbox"]["jobs"].clear()
            self.m["birchbox"]["running"].clear()
            with self.on("birchbox") as cfg:  # box machines main is told it stopped, never "running" forever
                st = adm.machines_main_status(cfg, res["run"])
            self.assertFalse(st.get("running"), st)
            return None
        with self.on("birchbox") as cfg:
            return adm.machines_main_status(cfg, res["run"])

    def settle(self):
        """Both machines are back; each runs a few fed-syncs (the hand-over parts of them)."""
        for m in self.m.values():
            m["jobs"].clear()
            m["running"].clear()
        friends = {"dave": {"uid": 2000}, "kai": {"uid": 2001}}
        for _ in range(3):
            with self.on("oakbox") as cfg:
                adm.handover_recover(cfg)
            with self.on("birchbox") as cfg:
                adm.handover_recover(cfg)
                if adm.handover_state().get("pending"):
                    adm.fed_finish_handover(cfg, adm.fed_state(), "birchbox", time.time(), friends)

    def published(self, name):
        """The roster fed-sync would publish for `name` now."""
        with self.on(name):
            reg = sb.registry()["users"]
            users = {n: u(r["uid"], r.get("status", "active"), home=r.get("home_box") or name)
                     for n, r in reg.items() if n in self.m[name]["passwd"]}
            return f.build_roster(name, f.role(sb.load_config()), users, time.time_ns() // 1_000_000,
                                  int(time.time()), handover=adm.roster_handover(adm.handover_state()))

    def converged(self, label):
        a, b = self.files("birchbox"), self.files("oakbox")
        ha, hb = self.state("birchbox"), self.state("oakbox")
        self.assertFalse(ha.get("pending") or ha.get("stepping"), (label, ha))
        self.assertFalse(adm.taking_over(hb), (label, hb))
        self.assertFalse(os.path.exists(os.path.join(self.m["birchbox"]["dir"], "fed", "handover.json")), label)
        self.assertEqual(sorted([a["role"], b["role"]]), ["primary", "secondary"], label)
        docs = {"birchbox": self.published("birchbox"), "oakbox": self.published("oakbox")}
        main = "oakbox" if b["role"] == "primary" else "birchbox"
        self.assertEqual(f.primaries(docs, time.time()), [main], label)  # a third machine sees one main machine
        plan = f.plan_accounts(docs[main], {"dave": {"uid": 2000, "status": "active", "home_box": "birchbox"}},
                               {"dave": 2000}, 2000, 2999, docs)
        if main == "birchbox":  # none of it: both machines exactly as before
            self.assertEqual(b, self.before["oakbox"], label)
            self.assertEqual(a, self.before["birchbox"], label)
            self.assertNotIn(("rehome", "dave", "birchbox"), plan, label)
        else:  # all of it
            self.assertEqual(hb.get("state"), "done", label)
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

    def test_a_kill_at_any_point_on_either_machine_ends_in_one_main_machine(self):
        res = self.hand_over_via_job()  # a clean run first
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(self.converged("no crash"), "oakbox")
        seen, points = set(), {}
        for side in ("birchbox", "oakbox"):
            n = 1
            while True:
                self.reset()
                self.arm, self.count = (side, n), 0
                self.hand_over_via_job()
                crashed = self.arm is None
                self.arm = None
                self.settle()
                seen.add(self.converged(f"{side} killed before write {n}"))
                if not crashed:
                    break
                n += 1
            points[side] = n - 1
        self.assertGreater(points["birchbox"], 5, points)  # the runs really went through the writes
        self.assertGreater(points["oakbox"], 8, points)
        self.assertEqual(seen, {"birchbox", "oakbox"})  # early kills undo it, late ones finish it

    def test_a_kill_during_recovery_is_recovered_too(self):
        # oakbox is killed half way through taking over, then again at each point of undoing that
        n = 1
        while True:
            self.reset()
            self.run_jobs = False   # birchbox stops waiting; oakbox's job runs afterwards and is killed half way
            self.hand_over_via_job()
            hs = self.state("birchbox")
            with self.on("birchbox") as cfg:  # as if oakbox's job had fetched the package before birchbox withdrew it
                sb.write_json(adm.HANDOVER_FILE, f.wire(adm.handover_package(cfg, "birchbox", "oakbox", hs["hid"],
                                                                             hs["at"])[0], adm.FED_KEY))
            self.arm, self.count = ("oakbox", 5), 0
            with contextlib.suppress(Crash):
                self.jobs("oakbox")
            self.assertIsNone(self.arm)
            self.m["oakbox"]["running"].clear()
            self.assertEqual(self.state("oakbox").get("state"), "applying")
            self.arm, self.count = ("oakbox", n), 0
            try:
                with self.on("oakbox") as cfg:
                    adm.handover_recover(cfg)
            except Crash:
                pass
            crashed = self.arm is None
            self.arm = None
            self.settle()
            self.assertEqual(self.converged(f"recovery killed before write {n}"), "birchbox")
            if not crashed:
                break
            n += 1
        self.assertGreater(n, 2)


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

    def test_a_dropped_hand_over_removes_the_package(self):
        self.run_jobs = False
        self.handover()
        with self.on("birchbox"):
            sb.write_json(adm.HANDOVER_FILE, {"doc": "{}", "sig": "x"})  # left behind by a crash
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
        def broken(me):
            raise Crash()
        with mock.patch.object(adm, "take_switch", broken):
            res = self.handover()   # oakbox recorded done, then was killed before switching its role
        self.assertNotIn("BOX_ROLE=primary", self.conf("oakbox"))
        self.assertTrue(res.get("unconfirmed"), res)   # main-check says "applying" until it switched
        with self.on("oakbox") as cfg:
            self.assertEqual(adm.handover_recover(cfg), "switched")
        self.assertIn("BOX_ROLE=primary", self.conf("oakbox"))
        self.assertEqual(self.finish()[0], "secondary")

    def test_undo_removes_what_the_take_over_created_and_puts_comments_back(self):
        os.unlink(os.path.join(self.m["oakbox"]["dir"], "users.json"))  # oakbox had no registry file before
        self.put(self.m["oakbox"], "users.json", {"users": {"dave": {"uid": 2000, "status": "active",
                                                                     "home_box": "birchbox"}}})
        self.assertFalse(os.path.exists(os.path.join(self.m["oakbox"]["dir"], "shared.json")))

        def broken(cfg, servers, by=""):
            real_write = sbshared._write
            real_write(os.path.join(sbshared.SYSTEMD_DIR, sbshared.unit("folio")), "x")
            os.makedirs(os.path.join(sbshared.SYSTEMD_DIR, sbshared.unit("folio") + ".d"), exist_ok=True)
            with open(os.path.join(sbshared.SYSTEMD_DIR, sbshared.unit("folio") + ".d", "50-keep-running.conf"),
                      "w") as fh:
                fh.write("x")
            sbshared.save({"folio": {"port": 19001}})
            raise OSError("disk full")
        with mock.patch.object(sbshared, "adopt", broken):
            res = self.handover()
        self.assertIn("put everything back", res["error"])
        self.assertFalse(os.path.exists(os.path.join(self.m["oakbox"]["dir"], "shared.json")))  # it created it
        self.assertEqual(os.listdir(os.path.join(self.m["oakbox"]["dir"], "systemd")), [])  # unit and drop-in
        self.assertEqual(self.m["oakbox"]["gecos"]["dave"], "sharedbox copy from birchbox")


if __name__ == "__main__":
    unittest.main()
