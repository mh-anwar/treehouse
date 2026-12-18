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

    def guard(self, docs, conns="down", cfg=None):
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
                contextlib.redirect_stderr(io.StringIO()):
            return adm.public_guard(cfg)

    def test_cloudflares_answer_wins(self):
        now = int(time.time())
        docs = {"oakbox": roster("oakbox", "primary", ts=now, public="tun1")}
        self.assertEqual(self.guard(docs, conns=[]), "")  # the roster says so, Cloudflare sees no connector
        self.assertIn("running connector", self.guard({}, conns=[{"origin_ips": ["198.51.100.1"]}]))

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


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
def load_web():
    argv, sys.argv = sys.argv, ["sharedbox-web"]
    try:
        return load("sbweb_handover", "sharedbox-web")
    finally:
        sys.argv = argv


WEB = load_web()


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
class HandOver(unittest.TestCase):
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
            self.m[name] = {"dir": d, "key": key, "conf": conf, "passwd": {}, "events": [], "jobs": []}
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
                m["jobs"].append(cmd[-1])
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        return run

    @contextlib.contextmanager
    def on(self, name):
        """Run as machine `name`: its paths, key, config and accounts."""
        m, d = self.m[name], self.m[name]["dir"]
        cfg = REAL_LOAD(m["conf"])
        pw = lambda n, uid: type("P", (), {"pw_name": n, "pw_uid": uid})()  # noqa: E731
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
            "POWER_NONCES": os.path.join(d, "fed", "nonces.json"), "fed_me": lambda c: name,
            "run": self.fake_run(m), "installed_commit": lambda: m.get("commit", "abc123")}.items()]
        patches += [mock.patch.object(sbshared, "LOCK", os.path.join(d, ".shared.lock")),
                    mock.patch.object(sbshared, "SYSTEMD_DIR", os.path.join(d, "systemd")),
                    mock.patch.object(adm.pwd, "getpwall", lambda: [pw(n, v) for n, v in m["passwd"].items()])]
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
        with self.on(to) as cfg:
            res = adm.handle_peer_power(cfg, "r1", {"action": "peer-power", "wire": w, "ip": self.IPS[frm]})
            if self.run_jobs:  # the job systemd-run started on that machine runs now
                self.jobs(to)
        if time.time() - t0 > self.WEB_WAIT:
            return {"ok": False, "error": "this machine is busy; try again in a minute"}
        return json.loads(json.dumps(res))

    def jobs(self, name):
        m = self.m[name]
        while m["jobs"]:
            m["jobs"].pop(0)
            with self.on(name) as cfg:
                adm.fed_take_main_run(cfg)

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
            role = adm.fed_finish_handover(cfg, st, adm.handover_state(), "birchbox", now or time.time(),
                                           {"dave": {"uid": 2000}, "kai": {"uid": 2001}})
            return role, st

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
            doc = adm.handover_package(cfg, "birchbox", "oakbox", hs["hid"], hs["at"])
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

    def test_a_take_over_that_died_without_an_outcome_is_dropped_once_it_cant_finish(self):
        self.run_jobs = False
        self.handover()   # oakbox said yes, then went down before its job ran: its state still says "taking"
        self.m["oakbox"]["jobs"] = []
        self.assertEqual(self.finish()[0], "primary")
        self.assertTrue(self.state("birchbox").get("pending"))   # too early: it could still be running
        hs = self.state("oakbox")
        self.put(self.m["oakbox"], os.path.join("fed", "handover-state.json"),
                 dict(hs, started=hs["started"] - 2 * f.HANDOVER_TTL - 60))
        self.assertEqual(self.finish()[0], "primary")
        self.assertFalse(self.state("birchbox").get("pending"))
        self.assertNotIn("BOX_ROLE=primary", self.conf("oakbox"))

    def test_dropped_when_the_new_machine_never_started_it(self):
        with self.on("birchbox"):
            sb.write_json(adm.HANDOVER_STATE, {"to": "oakbox", "hid": HID, "pending": True,
                                               "at": int(time.time()) - 7200, "started": int(time.time()) - 7200})
        self.assertEqual(self.finish()[0], "primary")
        self.assertFalse(self.state("birchbox").get("pending"))

    def test_lost_answer_settled_by_the_roster_when_the_new_machine_cant_be_asked(self):
        self.run_jobs = False
        self.handover()
        hs = self.state("birchbox")
        with self.on("birchbox") as cfg:
            sb.write_json(adm.HANDOVER_FILE, f.wire(adm.handover_package(cfg, "birchbox", "oakbox", hs["hid"],
                                                                         hs["at"]), adm.FED_KEY))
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


if __name__ == "__main__":
    unittest.main()
