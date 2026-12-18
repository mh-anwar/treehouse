"""Moving the main role between machines (`box machines main NAME`, sharedbox-admin fed-handover; lib/sbfed.py):
the package, re-homing on the other machines, two main machines followed by nobody, the public site guard, and a
whole hand-over between two faked machines with real ssh-keygen signatures.
    python3 -m unittest tests.test_handover -v"""

import contextlib
import importlib.machinery
import importlib.util
import json
import os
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

    def test_a_claim_the_new_main_machine_took_over_no_longer_counts(self):
        # the old main machine was turned off right after the hand-over: its last roster still says primary
        docs = {"birchbox": roster("birchbox", "primary", ts=NOW - 60),
                "oakbox": roster("oakbox", "primary", handover={"from": "birchbox", "at": NOW - 30, "id": HID})}
        self.assertEqual(f.primaries(docs, NOW), ["oakbox"])
        # but a primary roster from after that hand-over is a real disagreement again
        docs["birchbox"] = roster("birchbox", "primary", ts=NOW)
        self.assertEqual(f.primaries(docs, NOW), ["birchbox", "oakbox"])

    def test_stale_rosters_dont_count(self):
        docs = {"birchbox": roster("birchbox", "primary", ts=NOW - 3 * 86400)}
        self.assertEqual(f.primaries(docs, NOW), [])


class Rehome(unittest.TestCase):
    """A third machine's copies follow the main role to its new machine instead of reporting conflicts."""

    local = {"dave": {"uid": 2000, "status": "active", "home_box": "birchbox"}}

    def test_new_main_machine_says_it_took_over(self):
        up = roster("oakbox", "primary", {"dave": u(2000, home="oakbox")},
                    handover={"from": "birchbox", "at": NOW, "id": HID})
        self.assertEqual(f.plan_accounts(up, self.local, {"dave": 2000}, 2000, 2999), [("rehome", "dave", "birchbox")])

    def test_old_main_machine_says_it_handed_over(self):
        up = roster("oakbox", "primary", {"dave": u(2000, home="oakbox")})
        old = roster("birchbox", "secondary", handover={"to": "oakbox", "at": NOW, "id": HID})
        self.assertEqual(f.plan_accounts(up, self.local, {"dave": 2000}, 2000, 2999, {"birchbox": old}),
                         [("rehome", "dave", "birchbox")])

    def test_rehome_then_follows_the_new_main_machine(self):
        up = roster("oakbox", "primary", {"dave": u(2000, "suspended", home="oakbox")},
                    handover={"from": "birchbox", "at": NOW, "id": HID})
        acts = f.plan_accounts(up, self.local, {"dave": 2000}, 2000, 2999)
        self.assertEqual([a for a, _, _ in acts], ["rehome", "suspend"])

    def test_without_a_hand_over_it_stays_a_conflict(self):
        up = roster("oakbox", "primary", {"dave": u(2000, home="oakbox")})
        old = roster("birchbox", "primary")
        self.assertEqual(f.plan_accounts(up, self.local, {"dave": 2000}, 2000, 2999, {"birchbox": old})[0][0],
                         "conflict")
        # a local account (no home_box) is never taken over by a roster
        local = {"dave": {"uid": 2000, "status": "active"}}
        up = roster("oakbox", "primary", {"dave": u(2000, home="oakbox")},
                    handover={"from": "birchbox", "at": NOW, "id": HID})
        self.assertEqual(f.plan_accounts(up, local, {"dave": 2000}, 2000, 2999)[0][0], "conflict")

    def test_a_secondary_saying_it_handed_over_doesnt_make_the_new_one_primary(self):
        up = roster("oakbox", "secondary", {"dave": u(2000, home="oakbox")})
        old = roster("birchbox", "secondary", handover={"to": "oakbox", "at": NOW, "id": HID})
        self.assertFalse(f.handed_over("birchbox", up, old))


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
        d = roster("oakbox", "primary", handover={"from": "birchbox", "at": NOW, "id": HID}, public=True)
        self.assertEqual(d["handover"], {"from": "birchbox", "at": NOW, "id": HID})
        self.assertTrue(d["public"])
        self.assertNotIn("handover", roster("oakbox", "primary", handover={"from": "x", "at": NOW, "id": "short"}))
        self.assertNotIn("public", roster("oakbox", "primary"))
        self.assertEqual(f.public_sites({"oakbox": d, "birchbox": roster("birchbox", "secondary")}, NOW), ["oakbox"])

    def test_check_handover(self):
        doc = f.build_handover("birchbox", "oakbox", {"dave": {"uid": 2000}}, {}, {}, {}, NOW, HID)
        self.assertEqual(f.check_handover(doc, "birchbox", "oakbox", NOW + 5, HID), (True, ""))
        self.assertFalse(f.check_handover(doc, "birchbox", "elmbox", NOW, HID)[0])         # someone else's
        self.assertFalse(f.check_handover(doc, "elmbox", "oakbox", NOW, HID)[0])           # from someone else
        self.assertFalse(f.check_handover(doc, "birchbox", "oakbox", NOW, "f" * 32)[0])    # another hand-over
        self.assertFalse(f.check_handover(doc, "birchbox", "oakbox", NOW + 3600, HID)[0])  # too old
        self.assertFalse(f.check_handover(roster("birchbox", "primary"), "birchbox", "oakbox", NOW, HID)[0])

    def test_merge(self):
        users = {"dave": {"uid": 2000, "status": "active", "email": "dave@example.net", "home_box": "x"},
                 "kai": {"uid": 2001, "status": "suspended"}}
        local = {"dave": {"uid": 2000, "status": "active", "home_box": "birchbox"},
                 "zed": {"uid": 2005, "status": "suspended", "home_box": "birchbox"}}
        recs, taken, skipped, problems = f.merge_handover(users, local, {"dave": 2000, "zed": 2005}, 2000, 2999)
        self.assertEqual((taken, skipped, problems), (["dave"], ["kai"], []))
        self.assertEqual(recs["dave"], {"uid": 2000, "status": "active", "email": "dave@example.net"})
        self.assertEqual(recs["zed"], local["zed"])  # records only this machine has stay as they are

    def test_merge_refuses(self):
        users = {"dave": {"uid": 2000, "status": "active"}}
        self.assertIn("no account here", f.merge_handover(users, {}, {}, 2000, 2999)[3][0])
        self.assertIn("uid 2002 here", f.merge_handover(users, {"dave": {}}, {"dave": 2002}, 2000, 2999)[3][0])
        self.assertIn("isn't a copy", f.merge_handover(users, {}, {"dave": 2000}, 2000, 2999)[3][0])
        self.assertIn("not a friend", f.merge_handover({"root": {"uid": 0}}, {}, {}, 2000, 2999)[3][0])


class TunnelGuard(unittest.TestCase):
    def test_live_elsewhere(self):
        self.assertEqual(sbcloudflare.live_elsewhere(True, ["oakbox"], [{"origin_ips": ["198.51.100.1"]}]), "")
        self.assertIn("oakbox runs", sbcloudflare.live_elsewhere(False, ["oakbox"], None))
        why = sbcloudflare.live_elsewhere(False, [], [{"origin_ips": ["198.51.100.1"]}])
        self.assertIn("198.51.100.1", why)
        self.assertEqual(sbcloudflare.live_elsewhere(False, [], []), "")
        self.assertEqual(sbcloudflare.live_elsewhere(False, [], None), "")  # API unreachable: rosters only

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

    def test_public_guard_uses_the_rosters(self):
        cfg = {"BOXES": "birchbox=100.64.0.1 oakbox=100.64.0.2", "CF_ACCOUNT_ID": "", "CF_TUNNEL_ID": ""}
        st = {"docs": {"oakbox": roster("oakbox", "primary", ts=int(time.time()), public=True)}, "applied": {}}
        with mock.patch.object(adm, "tunnel_running", lambda: False), \
                mock.patch.object(adm, "fed_state", lambda: st), mock.patch.object(adm, "fed_me", lambda c: "birchbox"):
            self.assertIn("oakbox runs the public site", adm.public_guard(cfg))
            with mock.patch.object(adm, "tunnel_running", lambda: True):
                self.assertEqual(adm.public_guard(cfg), "")
            st["docs"]["oakbox"].pop("public")
            self.assertEqual(adm.public_guard(cfg), "")

    def test_install_asks_the_guard_before_starting_the_tunnel(self):
        with open(os.path.join(ROOT, "install.sh")) as fh:
            text = fh.read()
        i = text.index("cloudflare guard")
        self.assertLess(i, text.index("do_ systemctl enable sharedbox-cloudflared.service"))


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
class HandOver(unittest.TestCase):
    """birchbox (main) hands the role to oakbox; both are faked in this process with their own state folders,
    signing keys and config. Requests between them go through the real signed power requests and checks."""

    BOXES = "birchbox=100.64.0.1 oakbox=100.64.0.2 elmbox=100.64.0.3"
    IPS = {"birchbox": "100.64.0.1", "oakbox": "100.64.0.2"}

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
            self.m[name] = {"dir": d, "key": key, "conf": conf, "passwd": {}, "events": []}
        for name in self.m:  # each trusts the other's key
            lines = []
            for o in self.m:
                if o != name:
                    with open(self.m[o]["key"] + ".pub") as fh:
                        lines.append(f.signer_line(o, fh.read()))
            with open(os.path.join(self.m[name]["dir"], "etc", "allowed_signers"), "w") as fh:
                fh.write("\n".join(lines) + "\n")
            for n, v in (("update.json", {"commit_full": "abc123"}),):
                with open(os.path.join(self.m[name]["dir"], n), "w") as fh:
                    json.dump(v, fh)
        real_write = sb.write_json
        for p in (mock.patch.object(sb, "write_json", lambda path, data, mode=0o644, owner=None:
                                    real_write(path, data, mode)),
                  mock.patch.object(adm, "_secure_dir", lambda path, mode, owner=0: os.makedirs(path, exist_ok=True)),
                  mock.patch.object(adm, "gate_dirs", lambda: os.getgid()),
                  mock.patch.object(sbshared, "ensure_base", lambda cfg: False),
                  mock.patch.object(sbshared, "_sctl", lambda *a: (True, "")),
                  mock.patch.object(sbpower, "post", self.post),
                  mock.patch.object(f, "fetch_handover", self.fetch),
                  mock.patch.object(sb, "log_event", lambda kind, user=None, **kw: self.here()["events"].append(kind))):
            p.start()
            self.addCleanup(p.stop)
        self.cur = []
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
        for n in self.m:  # each machine's published roster, as fed-sync last wrote it
            with self.on(n):
                users = {k: u(v, home=n if n == "birchbox" else "birchbox") for k, v in self.m[n]["passwd"].items()}
                doc = f.build_roster(n, "primary" if n == "birchbox" else "secondary", users,
                                     time.time_ns() // 1_000_000, int(time.time()))
                real_write(adm.FED_ROSTER, f.wire(doc, adm.FED_KEY), 0o644)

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
            "run": lambda cmd, check=True, **kw: m["events"].append(" ".join(cmd)),
            "installed_commit": lambda: m.get("commit", "abc123")}.items()]
        patches += [mock.patch.object(sbshared, "LOCK", os.path.join(d, ".shared.lock")),
                    mock.patch.object(sbshared, "SYSTEMD_DIR", os.path.join(d, "systemd")),
                    mock.patch.object(adm.pwd, "getpwall", lambda: [pw(n, v) for n, v in m["passwd"].items()])]
        self.cur.append(name)
        with contextlib.ExitStack() as st:
            for p in patches:
                st.enter_context(p)
            m["cfg"] = cfg
            yield cfg
        self.cur.pop()

    def post(self, ip, port, w, timeout=20):
        """sbpower.post: the request arrives at the machine with that address (its web passes it to root)."""
        frm = self.cur[-1]
        to = next(n for n, a in self.IPS.items() if a == ip)
        if self.m[to].get("down"):
            return {"ok": False, "error": "not reachable"}
        with self.on(to) as cfg:
            res = adm.handle_peer_power(cfg, "r1", {"action": "peer-power", "wire": w, "ip": self.IPS[frm]})
        if self.m[to].get("answer_lost") and json.loads(w["doc"])["op"] == "take-main":
            return {"ok": False, "error": "this machine is busy; try again in a minute"}
        return json.loads(json.dumps(res))

    def fetch(self, ip, port, timeout=60):
        """sbfed.fetch_handover: GET /api/peer/handover from the machine at ip, as its web serves it."""
        frm = next(n for n, a in self.IPS.items() if a == ip)
        path = os.path.join(self.m[frm]["dir"], "fed", "handover.json")
        if not os.path.exists(path):
            return None, "nothing offered (the hand-over ended?)"
        with open(path) as fh:
            w = json.load(fh)
        to = json.loads(w["doc"])["to"]
        return (w, "") if self.IPS.get(to) == self.IPS[self.cur[-1]] else (None, "it isn't meant for this machine")

    def roster_of(self, name):
        return json.loads(self.get(name, os.path.join("fed", "roster.json"))["doc"])

    def handover(self, **kw):
        with self.on("birchbox") as cfg:
            return adm.fed_handover(cfg, "oakbox", "ada", **kw)

    def test_hand_over(self):
        res = self.handover()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["taken"], ["dave"])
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
        self.assertEqual((ro["role"], ro["handover"]["from"], ro["users"]["dave"]["home"]),
                         ("primary", "birchbox", "oakbox"))
        # birchbox: a secondary whose dave is a copy from oakbox; kai stays its own
        b = self.get("birchbox", "users.json")["users"]
        self.assertEqual(b["dave"]["home_box"], "oakbox")
        self.assertNotIn("home_box", b["kai"])
        self.assertIn("BOX_ROLE=secondary", self.conf("birchbox"))
        rb = self.roster_of("birchbox")
        self.assertEqual((rb["role"], rb["handover"]["to"]), ("secondary", "oakbox"))
        self.assertFalse(os.path.exists(os.path.join(self.m["birchbox"]["dir"], "fed", "handover.json")))
        self.assertTrue(any(n.startswith("handover-backup-") for n in os.listdir(
            os.path.join(self.m["oakbox"]["dir"], "fed"))))
        self.assertIn("main_handed_over", self.m["birchbox"]["events"])
        self.assertIn("sharedbox copy from oakbox", " ".join(self.m["birchbox"]["events"]))
        # a third machine sees both rosters: one main machine, and its copy of dave moves to oakbox
        docs = {"birchbox": rb, "oakbox": ro}
        self.assertEqual(f.primaries(docs, time.time()), ["oakbox"])
        local = {"dave": {"uid": 2000, "status": "active", "home_box": "birchbox"}}
        self.assertEqual(f.plan_accounts(ro, local, {"dave": 2000}, 2000, 2999, docs)[0], ("rehome", "dave", "birchbox"))
        # and asking again changes nothing: birchbox isn't the main machine any more
        with self.on("birchbox") as cfg:
            self.assertIn("isn't the main machine", adm.fed_handover(cfg, "oakbox", "ada")["error"])

    def test_refusals_change_nothing(self):
        before = {n: (self.conf(n), self.get(n, "users.json")) for n in self.m}

        def same():
            for n in self.m:
                self.assertEqual((self.conf(n), self.get(n, "users.json")), before[n])
            self.assertFalse(os.path.exists(os.path.join(self.m["birchbox"]["dir"], "fed", "handover.json")))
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

    def test_refused_by_the_new_machine(self):
        with mock.patch.object(f, "fetch_handover", lambda ip, port, timeout=60: (None, "not reachable")):
            res = self.handover()
        self.assertFalse(res["ok"])
        self.assertIn("oakbox didn't take over: couldn't get the package from birchbox", res["error"])
        self.assertIn("Nothing changed", res["error"])
        self.assertIn("BOX_ROLE=secondary", self.conf("oakbox"))
        self.assertNotIn("BOX_ROLE=secondary", self.conf("birchbox"))
        self.assertFalse(self.pending("birchbox"))
        self.assertFalse(os.path.exists(os.path.join(self.m["birchbox"]["dir"], "fed", "handover.json")))

    def test_package_signed_by_another_key_is_refused(self):
        other = os.path.join(self.tmp, "other")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", other], check=True)
        real = self.fetch

        def forged(ip, port, timeout=60):
            w, why = real(ip, port, timeout)
            return (f.wire(json.loads(w["doc"]), other), "") if w else (w, why)
        with mock.patch.object(f, "fetch_handover", forged):
            res = self.handover()
        self.assertIn("bad signature", res["error"])
        self.assertNotIn("BOX_ROLE=primary", self.conf("oakbox"))

    def pending(self, name):
        with self.on(name):
            return bool(adm.handover_state().get("pending"))

    def test_lost_answer_is_settled_by_the_new_main_machines_roster(self):
        self.m["oakbox"]["answer_lost"] = True
        res = self.handover()
        self.assertTrue(res.get("unconfirmed"), res)
        self.assertTrue(self.pending("birchbox"))
        self.assertNotIn("BOX_ROLE=secondary", self.conf("birchbox"))
        # oakbox did take it; birchbox's next sync sees oakbox's roster and steps down by itself
        ro = self.roster_of("oakbox")
        with self.on("birchbox") as cfg:
            st = {"docs": {"oakbox": ro}, "applied": {}, "log": []}
            role = adm.fed_finish_handover(cfg, st, adm.handover_state(), "birchbox", time.time(),
                                           {"dave": {"uid": 2000}, "kai": {"uid": 2001}})
        self.assertEqual(role, "secondary")
        self.assertFalse(self.pending("birchbox"))
        self.assertEqual(self.get("birchbox", "users.json")["users"]["dave"]["home_box"], "oakbox")
        self.assertIn("BOX_ROLE=secondary", self.conf("birchbox"))

    def test_lost_request_is_dropped_after_an_hour(self):
        self.m["oakbox"]["down"] = True
        with self.on("birchbox") as cfg:
            sb.write_json(adm.HANDOVER_STATE, {"to": "oakbox", "at": int(time.time()) - 2 * 3600, "id": HID,
                                               "pending": True})
            st = {"docs": {"oakbox": self.roster_of("oakbox")}, "applied": {}, "log": []}
            self.assertEqual(adm.fed_finish_handover(cfg, st, adm.handover_state(), "birchbox", time.time(), {}),
                             "primary")
        self.assertFalse(self.pending("birchbox"))

    def test_web_serves_the_package_only_to_its_machine(self):
        argv, sys.argv = sys.argv, ["sharedbox-web"]
        try:
            web = load("sbweb_handover", "sharedbox-web")
        finally:
            sys.argv = argv
        path = os.path.join(self.tmp, "handover.json")
        with open(path, "w") as fh:
            json.dump({"doc": json.dumps({"to": "oakbox"}), "sig": "x"}, fh)
        with mock.patch.object(web, "HANDOVER_FILE", path), mock.patch.dict(web.CFG, {"BOXES": self.BOXES}):
            self.assertIsNotNone(web.handover_body("100.64.0.2"))
            self.assertIsNotNone(web.handover_body("::ffff:100.64.0.2"))
            self.assertIsNone(web.handover_body("100.64.0.3"))
            self.assertIsNone(web.handover_body("127.0.0.1"))
            os.unlink(path)
            self.assertIsNone(web.handover_body("100.64.0.2"))


if __name__ == "__main__":
    unittest.main()
