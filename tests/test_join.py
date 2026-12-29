"""Machines that join and leave by themselves (lib/sbjoin.py, lib/sbadminjoin.py): the code and its proof, and a whole group of
faked machines with real signatures, the real fed-sync and the real request handlers, attacked the ways docs/joining.md lists.
    python3 -m unittest tests.test_join -v"""

import contextlib
import io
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
sys.path.insert(0, os.path.join(ROOT, "tests"))
import sbtestenv  # noqa: E402,F401  (first: throwaway conf/state for the run)
import sbcommon as sb  # noqa: E402
import sbfed as f  # noqa: E402
import sbjoin as j  # noqa: E402
import sbpower  # noqa: E402

adm = sbtestenv.load_admin()
REAL_LOAD, REAL_TIME = sb.load_config, time.time
IPS = {"birchbox": "100.64.0.1", "oakbox": "100.64.0.2", "elmbox": "100.64.0.3", "cedarbox": "100.64.0.9", "mallory": "100.64.0.66"}


class Code(unittest.TestCase):
    def test_a_code_carries_the_address_and_survives_how_people_type(self):
        code = j.new_code("100.101.102.103")
        self.assertRegex(code, r"^[0-3][0-9A-Z]{4}(-[0-9A-Z]{5}){4}$")
        ip, tidy = j.read_code(code.lower().replace("-", "  ").replace("0", "o").replace("1", "l"))
        self.assertEqual((ip, tidy), ("100.101.102.103", code.replace("-", "")))
        self.assertTrue(j.looks_like_code(code))
        self.assertFalse(j.looks_like_code("birchbox"))

    def test_a_typing_mistake_is_said_before_anything_is_sent(self):
        code, missed = j.new_code("100.64.0.1").replace("-", ""), 0
        for i in range(len(code)):
            try:
                j.read_code(code[:i] + j.ALPHABET[(j.ALPHABET.index(code[i]) + 1) % 32] + code[i + 1:])
                missed += 1
            except ValueError:
                pass
        self.assertLess(missed, 6)      # one check character: 31 of 32 mistakes
        for bad in ("", "birchbox", code[:-1], code + "0", None):
            self.assertRaises(ValueError, j.read_code, bad)

    def test_two_codes_share_nothing_but_the_address(self):
        a, b = (j.new_code("100.64.0.1").split("-") for _ in range(2))
        self.assertEqual(a[0], b[0])
        self.assertFalse(set(a[1:]) & set(b[1:]))


class Proof(unittest.TestCase):
    def setUp(self):
        self.code = j.new_code("100.64.0.1")
        self.ver = j.verifier(self.code, "cedarbox")
        self.body = j.make_request("check", self.code, "cedarbox", "100.64.0.9")

    def test_the_right_code_for_the_right_name(self):
        self.assertEqual(j.check_request(self.body, self.ver)["name"], "cedarbox")
        self.assertIsNone(j.check_request(self.body, j.verifier(self.code, "oakbox")))
        self.assertIsNone(j.check_request(self.body, j.verifier(j.new_code("100.64.0.1"), "cedarbox")))

    def test_every_field_is_covered(self):
        doc = json.loads(self.body["doc"])
        for k in doc:
            changed = dict(self.body, doc=f.encode(dict(doc, **{k: "x"})).decode())
            self.assertIsNone(j.check_request(changed, self.ver), k)

    def test_what_the_main_machine_keeps_cant_make_a_proof(self):
        # someone who read joins.json: neither value works as the client key
        for v in self.ver.values():
            data = self.body["doc"].encode()
            forged = dict(self.body, proof=j._xor(bytes.fromhex(v), j._mask(bytes.fromhex(self.ver["stored"]), data)).hex())
            self.assertIsNone(j.check_request(forged, self.ver))
        self.assertNotIn(j.tidy(self.code), json.dumps(self.ver))

    def test_garbage_is_refused_not_raised(self):
        for bad in ({}, {"doc": 5, "proof": "x"}, {"doc": "{}", "proof": "zz"}, {"doc": "[]", "proof": "00" * 32}, {"doc": "{}", "proof": "00"}):
            self.assertIsNone(j.check_request(bad, self.ver))
            self.assertEqual(j.peek_name(bad), "")

    def test_only_the_machine_that_made_the_code_can_answer(self):
        ans = j.make_answer(self.ver, self.body, {"ok": True})
        self.assertTrue(j.read_answer(self.code, "cedarbox", self.body, ans)["ok"])
        other = j.make_request("check", self.code, "cedarbox", "100.64.0.9")
        self.assertIsNone(j.read_answer(self.code, "cedarbox", other, ans))          # an answer to an earlier request
        fake = j.make_answer(j.verifier(j.new_code("100.64.0.1"), "cedarbox"), self.body, {"ok": True})
        self.assertIsNone(j.read_answer(self.code, "cedarbox", self.body, fake))
        self.assertIsNone(j.read_answer(self.code, "cedarbox", self.body, dict(ans, doc=ans["doc"].replace("true", "false"))))


def key(tag):
    import base64
    blob = b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + tag.encode().ljust(32, b"x")
    return "ssh-ed25519 " + base64.b64encode(blob).decode()


class TheList(unittest.TestCase):
    """sbjoin.plan: what a machine changes to match the main machine's list."""

    def lst(self, machines, removed=None):
        return j.clean_list({"machines": {n: {"ip": IPS[n], "key": key(n), "at": at} for n, at in machines.items()},
                             "removed": removed or {}})

    def test_only_machines_that_were_added_with_a_code(self):
        lst = self.lst({"birchbox": 0, "oakbox": 0, "elmbox": 0, "cedarbox": 5})
        boxes, pins = {"birchbox": IPS["birchbox"], "oakbox": IPS["oakbox"]}, {"birchbox": key("birchbox")}
        self.assertEqual([p[:2] for p in j.plan(lst, boxes, pins, "oakbox", "birchbox")], [("add", "cedarbox")])
        # a machine that joined with a code takes the ones linked by hand too
        self.assertEqual([p[:2] for p in j.plan(lst, boxes, pins, "oakbox", "birchbox", everything=True)],
                         [("add", "cedarbox"), ("add", "elmbox")])

    def test_a_trusted_key_is_never_replaced(self):
        lst = self.lst({"cedarbox": 5})
        got = j.plan(lst, {"cedarbox": IPS["cedarbox"]}, {"cedarbox": key("old")}, "oakbox", "birchbox")
        self.assertEqual(got[0][:2], ("conflict", "cedarbox"))
        # ... unless that key was removed: then it is a machine set up anew
        lst = self.lst({"cedarbox": 5}, {j.short(key("old")): {"name": "cedarbox", "at": 4}})
        got = j.plan(lst, {"cedarbox": IPS["cedarbox"]}, {"cedarbox": key("old")}, "oakbox", "birchbox")
        self.assertEqual([p[:2] for p in got], [("remove", "cedarbox"), ("add", "cedarbox")])

    def test_an_address_of_another_machine_isnt_taken(self):
        lst = self.lst({"cedarbox": 5})
        got = j.plan(lst, {"elmbox": IPS["cedarbox"]}, {"elmbox": key("elmbox")}, "oakbox", "birchbox")
        self.assertEqual(got[0][:2], ("conflict", "cedarbox"))

    def test_the_main_machine_and_this_one_are_never_removed(self):
        gone = {j.short(key(n)): {"name": n, "at": 1} for n in ("birchbox", "oakbox")}
        self.assertEqual(j.plan(self.lst({}, gone), {}, {"birchbox": key("birchbox"), "oakbox": key("oakbox")}, "oakbox", "birchbox"), [])

    def test_two_entries_with_one_address_or_key_both_go(self):
        lst = j.clean_list({"machines": {"a": {"ip": IPS["elmbox"], "key": key("a"), "at": 1}, "b": {"ip": IPS["elmbox"], "key": key("b"), "at": 1},
                                         "c": {"ip": "8.8.8.8", "key": key("c"), "at": 1}, "d": {"ip": IPS["oakbox"], "key": "junk", "at": 1},
                                         "E x": {"ip": IPS["oakbox"], "key": key("e"), "at": 1}}})
        self.assertEqual(lst["machines"], {})

    def test_whose_list_counts(self):
        def doc(box, role="primary", **kw):
            return dict({"box": box, "role": role}, **kw)
        hid = "0" * 32
        new = doc("elmbox", handover={"from": "birchbox", "id": hid, "at": 1})
        self.assertTrue(j.follows("", "oakbox", doc("birchbox"), {}, {}))
        self.assertTrue(j.follows("birchbox", "oakbox", doc("birchbox"), {}, {}))
        self.assertFalse(j.follows("birchbox", "oakbox", new, {}, {}))                                # its word alone
        self.assertFalse(j.follows("birchbox", "oakbox", new, {"birchbox": doc("birchbox")}, {}))     # the old one says nothing
        said = doc("birchbox", "secondary", handover={"to": "elmbox", "id": hid, "at": 1})
        self.assertTrue(j.follows("birchbox", "oakbox", new, {"birchbox": said}, {}))
        self.assertFalse(j.follows("birchbox", "birchbox", new, {}, {"to": "oakbox", "done": 5}))     # this one handed over to another
        self.assertTrue(j.follows("birchbox", "birchbox", new, {}, {}))                               # its role was set by hand
        self.assertTrue(j.follows("birchbox", "birchbox", new, {}, {"to": "elmbox", "done": 5}))

    def test_the_owner_accounts_ssh(self):
        m = {"cedarbox": {"at": 5}, "pinebox": {"at": 6, "owner_out": True}}
        may = {(a, b): j.owner_may(a, b, m) for a in ("birchbox", "cedarbox", "pinebox") for b in ("birchbox", "oakbox", "cedarbox", "pinebox") if a != b}
        self.assertTrue(may["birchbox", "cedarbox"] and may["birchbox", "pinebox"])      # the ones from before get in
        self.assertFalse(may["cedarbox", "birchbox"] or may["cedarbox", "pinebox"])      # a new one gets in nowhere by itself
        self.assertTrue(may["pinebox", "birchbox"] and may["pinebox", "cedarbox"])       # ... unless that was asked for
        self.assertFalse(may["birchbox", "oakbox"])                                      # nothing is added between old ones


class Crash(BaseException):
    """The machine stops here."""


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
class Group(unittest.TestCase):
    """birchbox (main), oakbox and elmbox are linked by hand, as before; cedarbox is new and mallory is some other computer in
    the same Tailscale network."""

    LINKED = ("birchbox", "oakbox", "elmbox")
    _keys = None

    @classmethod
    def setUpClass(cls):
        cls.keydir = tempfile.mkdtemp(prefix="sbjoin-keys-")
        for n in IPS:
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", n, "-f", os.path.join(cls.keydir, n)], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.keydir, True)

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sbjoin-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ahead, self.cur, self.m, self.budget = 0, [], {}, None
        for n in IPS:
            self.machine(n)
        line = " ".join(f"{n}={IPS[n]}" for n in self.LINKED)
        for n in self.LINKED:
            self.conf(n, f"BOXES={line}\n" + ("" if n == "birchbox" else "BOX_ROLE=secondary\nSHARE_SETTINGS=on\n"))
            with open(self.path(n, "etc/allowed_signers"), "w") as fh:
                fh.writelines(f.signer_line(o, self.pub(o)) + "\n" for o in self.LINKED if o != n)
        self.m["birchbox"]["passwd"] = {"dave": 2000}
        self.write("birchbox", "users.json", {"users": {"dave": {"uid": 2000, "status": "active", "email": "dave@example.net"}}})
        real = sb.write_json, sb.write_json_durable, f.write_private, sb.set_config
        for p in (mock.patch.object(time, "time", lambda: REAL_TIME() + self.ahead),
                  mock.patch.object(sb, "write_json", lambda path, data, mode=0o644, owner=None: self.step() or real[0](path, data, mode)),
                  mock.patch.object(sb, "write_json_durable", lambda path, data, mode=0o644, owner=None: self.step() or real[0](path, data, mode)),
                  mock.patch.object(f, "write_private", lambda path, text, mode=0o600: self.step() or real[2](path, text, mode)),
                  mock.patch.object(sb, "set_config", lambda updates, path=None: self.step() or real[3](updates, path)),
                  mock.patch.object(sb, "nix_settings", lambda path=None: self.here().get("nix", {})),
                  mock.patch.object(sb, "tailscale_ip4", lambda: IPS[self.cur[-1]]),
                  mock.patch.object(sb, "log_event", lambda kind, user=None, **kw: self.here()["events"].append((kind, kw))),
                  mock.patch.object(adm, "tell_owner", lambda cfg, subject, text, urgent=False: self.here()["told"].append((subject, urgent))),
                  mock.patch.object(adm, "power_online", lambda cfg, me: {n for n in sb.boxes(cfg) if n == me or not self.m[n]["down"]}),
                  mock.patch.object(adm, "_join_sleep", self.sleep),
                  mock.patch.object(adm, "_sync_sleep", lambda s: setattr(self, "ahead", self.ahead + s)),
                  mock.patch.object(adm, "fed_power", lambda *a: None),
                  mock.patch.object(sbpower, "self_report", lambda: None),
                  mock.patch.object(sbpower, "post", self.power),
                  mock.patch.object(j, "post", self.join_post),
                  mock.patch.object(f, "fetch", self.fetch),
                  mock.patch.object(f, "fetch_key", lambda ip, port, timeout=5: self.pub(self.name_at(ip))),
                  mock.patch.object(adm, "mirror_create", self.mirror_create),
                  mock.patch.object(adm, "user_json", self.user_json)):
            p.start()
            self.addCleanup(p.stop)
        for n in self.LINKED * 2:
            self.sync(n)
        self.pump()

    # ----- one faked machine -----

    def machine(self, n):
        d = os.path.join(self.tmp, n)
        for sub in ("fed", "etc", "successor", "gate/invites"):
            os.makedirs(os.path.join(d, sub))
        for ext in ("", ".pub"):
            shutil.copy(os.path.join(self.keydir, n + ext), os.path.join(d, "etc", "box_ed25519" + ext))
        self.m[n] = {"dir": d, "down": False, "sync": False, "passwd": {}, "events": [], "told": [], "accounts": {}, "old": False}
        self.conf(n, "")
        self.write(n, "users.json", {"users": {}})
        open(self.path(n, "etc/allowed_signers"), "w").close()

    def path(self, n, rel):
        return os.path.join(self.m[n]["dir"], rel)

    def pub(self, n):
        with open(os.path.join(self.keydir, n + ".pub")) as fh:
            return fh.read()

    def read(self, n, rel):
        with open(self.path(n, rel), errors="replace") as fh:
            return fh.read()

    def write(self, n, rel, data):
        with open(self.path(n, rel), "w") as fh:
            json.dump(data, fh)

    def conf(self, n, text=None):
        if text is not None:
            with open(self.path(n, "etc/sharedbox.conf"), "w") as fh:
                fh.write("SERVICE_USER=nobody-here\nADMIN_USERS=ada\n" + text)
        return REAL_LOAD(self.path(n, "etc/sharedbox.conf"))

    def boxes(self, n):
        return sb.boxes(self.conf(n))

    def pins(self, n):
        with self.on(n):
            return adm.signers_keys()

    def here(self):
        return self.m[self.cur[-1]]

    def name_at(self, ip):
        return next(n for n, i in IPS.items() if i == ip)

    @contextlib.contextmanager
    def on(self, n):
        m, d = self.m[n], self.m[n]["dir"]
        conf = os.path.join(d, "etc", "sharedbox.conf")

        def pw(a):
            if a != "ada" and a not in m["passwd"]:
                raise KeyError(a)
            return type("P", (), {"pw_name": a, "pw_uid": m["passwd"].get(a, 1000), "pw_gid": 1, "pw_gecos": "sharedbox copy from birchbox" if n != "birchbox" else "sharedbox",
                                           "pw_dir": os.path.join(d, "home", a)})()

        def users(reg=None):
            return {a: dict(r) for a, r in sb.read_json(os.path.join(d, "users.json"))["users"].items() if a in m["passwd"]}
        fed = os.path.join(d, "fed")
        patches = [mock.patch.object(sb, k, v) for k, v in {
            "STATE_DIR": d, "CONF_PATH": conf, "REGISTRY": os.path.join(d, "users.json"), "GATE_DIR": os.path.join(d, "gate"),
            "load_config": lambda path=None: REAL_LOAD(conf), "friend_users": users, "owner_account": lambda cfg: pw("ada")}.items()]
        patches += [mock.patch.object(adm, k, v) for k, v in {
            "FED_KEY": os.path.join(d, "etc", "box_ed25519"), "FED_SIGNERS": os.path.join(d, "etc", "allowed_signers"),
            "FED_ROSTER": os.path.join(fed, "roster.json"), "FED_STATE": os.path.join(fed, "state.json"),
            "FED_DRIFT": os.path.join(fed, "settings-drift.json"), "FED_LOCK": os.path.join(fed, ".lock"),
            "HANDOVER_STATE": os.path.join(fed, "handover-state.json"), "HANDOVER_ABANDONED": os.path.join(fed, "abandoned.json"),
            "ACCOUNT_LOCK": os.path.join(d, ".accounts.lock"), "POWER_FILE": os.path.join(fed, "power.json"),
            "POWER_NONCES": os.path.join(fed, "nonces.json"), "BOOK": os.path.join(fed, "machines.json"),
            "MACHINES_BOOK": os.path.join(fed, "machines.json"), "JOINS": os.path.join(fed, "joins.json"),
            "JOINS_VIEW": os.path.join(fed, "joins-view.json"), "JOIN_FILE": os.path.join(d, "etc", "join.json"),
            "JOIN_RESULT": os.path.join(fed, "join-result.json"), "SYNC_ASKED": os.path.join(fed, "sync-asked"),
            "fed_me": lambda cfg: f.self_name(sb.boxes(cfg), IPS[n], n), "run": self.systemctl}.items()]
        patches += [mock.patch.object(adm.pwd, "getpwnam", pw),
                    mock.patch.object(adm.pwd, "getpwall", lambda: [pw(a) for a in m["passwd"]]),
                    mock.patch.object(adm.grp, "getgrall", lambda: []),
                    mock.patch.object(adm.grp, "getgrgid", lambda g: (_ for _ in ()).throw(KeyError(g))),
                    mock.patch.object(adm.grp, "getgrnam", lambda g: (_ for _ in ()).throw(KeyError(g))),
                    mock.patch.object(f, "FED_ETC", os.path.join(d, "etc"))]
        self.cur.append(n)
        try:
            with contextlib.ExitStack() as st, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                for p in patches:
                    st.enter_context(p)
                yield REAL_LOAD(conf)
        finally:
            self.cur.pop()

    # ----- what root, systemd and the accounts do there -----

    def step(self):
        """Before every lasting change: `budget` more of them, then the machine stops."""
        if self.budget is not None:
            if self.budget <= 0:
                raise Crash
            self.budget -= 1

    def systemctl(self, cmd, check=True, **kw):
        if cmd[-1] == "sharedbox-fed.service":
            if "--no-block" in cmd:
                self.here()["sync"] = True
            else:
                adm.fed_sync(sb.load_config())
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    def user_json(self, pw, args, payload=None, timeout=120):
        a = self.here()["accounts"].setdefault(pw.pw_name, {"forgot": []})
        if args == ["prepare"]:
            a["key"] = key(f"{pw.pw_name}@{self.cur[-1]}")
            return {"ok": True, "pubkey": a["key"], "own_keys": []}
        if args == ["apply"]:
            a["applied"] = payload
        if args == ["forget"]:
            a["forgot"].append(payload["name"])
        if args == ["link"]:
            away = [p for p in payload["peers"] if self.m[p]["down"]]
            a["linked"] = sorted(payload["peers"])
            return {"ok": True, "away": away}
        return {"ok": True}

    def mirror_create(self, cfg, name, uid, home_box):
        self.here()["passwd"][name] = uid
        reg = sb.read_json(sb.REGISTRY)
        reg["users"][name] = {"uid": uid, "status": "active", "limits": {}, "home_box": home_box}
        sb.write_json(sb.REGISTRY, reg)

    def sync(self, n):
        self.m[n]["sync"] = False
        with self.on(n) as cfg:
            adm.fed_sync(cfg)

    def pump(self, rounds=12):
        """Every sync someone asked for, until nobody asks any more."""
        for _ in range(rounds):
            todo = [n for n, m in self.m.items() if m["sync"] and not m["down"]]
            if not todo:
                return
            for n in todo:
                self.sync(n)
        self.fail("the machines never stop telling each other to sync")

    # ----- the network between them -----

    def power(self, ip, port, w, timeout=20, **kw):
        to, frm = self.name_at(ip), self.cur[-1]
        if self.m[to]["down"] or IPS[frm] not in self.boxes(to).values():
            return {"ok": False, "error": "it doesn't answer"}
        if self.m[to]["old"] and json.loads(w["doc"])["op"] in ("sync", "unlinked"):
            return {"ok": False, "error": "unknown request"}
        with self.on(to) as cfg:
            return json.loads(json.dumps(adm.handle_peer_power(cfg, "r", {"wire": w, "ip": IPS[frm]})))

    def fetch(self, ip, port, timeout=5):
        to, frm = self.name_at(ip), self.cur[-1]
        if self.m[to]["down"]:
            return None, "not reachable"
        if IPS[frm] not in self.boxes(to).values():
            return None, "doesn't list this machine in BOXES"
        w = sb.read_json(self.path(to, "fed/roster.json"))
        return (w, "") if w else (None, "no roster")

    def join_post(self, ip, port, body, timeout=75, frm=None):
        """/api/peer/join of the machine at ip, as sharedbox-web passes it on."""
        to, frm = self.name_at(ip), frm or self.cur[-1]
        if self.m[to].get("impostor"):
            return self.m[to]["impostor"](body), ""
        if self.m[to]["down"]:
            return None, "it doesn't answer"
        if not (sb.read_json(self.path(to, "fed/joins-view.json"), {}) or {}).get("open"):
            return None, "it isn't waiting for a new machine"
        with self.on(to) as cfg:
            res = adm.handle_peer_join(cfg, "r", {"wire": body, "ip": IPS[frm]})
        return json.loads(json.dumps(res.get("answer") or {"error": "not accepted"})), ""

    def sleep(self, s):
        self.ahead += s
        self.naps = getattr(self, "naps", 0) + 1
        hook = getattr(self, "while_asleep", None)
        if hook:
            hook()

    # ----- what people do -----

    def ask(self, n, op, box="", **kw):
        with self.on(n) as cfg:
            return adm.joining_action(cfg, "ada", dict(kw, op=op, box=box))

    def code(self, name="cedarbox", **kw):
        res = self.ask("birchbox", "add", name, **kw)
        self.assertTrue(res["ok"], res)
        return res["code"]

    def start(self, code, n="cedarbox", name=None):
        with self.on(n) as cfg:
            return adm.join_start(cfg, "ada", {"code": code, "name": name or n})

    def run_join(self, n="cedarbox"):
        with self.on(n) as cfg:
            adm.join_run(cfg)

    def join(self, code=None, n="cedarbox", name=None, **kw):
        self.assertTrue(self.start(code or self.code(n, **kw), n, name)["ok"])
        self.run_join(n)
        self.pump()

    def state(self, name="cedarbox"):
        return self.ask("birchbox", "joining", name)

    def result(self, n="cedarbox"):
        return sb.read_json(self.path(n, "fed/join-result.json"), {})


class Joining(Group):
    def test_the_new_machine_is_linked_with_every_other_one(self):
        self.join()
        for n in (*self.LINKED, "cedarbox"):
            self.assertEqual(set(self.boxes(n)), {*self.LINKED, "cedarbox"}, n)
            self.assertEqual(self.boxes(n)["cedarbox"], IPS["cedarbox"])
            for o, k in self.pins(n).items():
                self.assertEqual(k, f.key_id(self.pub(o)), (n, o))
            self.assertEqual(set(self.pins(n)), {*self.LINKED, "cedarbox"} - {n})
        got = self.state()
        self.assertEqual((got["state"], got["missing"], got["warnings"]), ("joined", [], []), got)
        cfg = self.conf("cedarbox")
        self.assertEqual((cfg["BOX_ROLE"], cfg["SHARE_SETTINGS"]), ("secondary", "on"))
        self.assertEqual(self.m["cedarbox"]["passwd"], {"dave": 2000})
        for n in ("birchbox", "oakbox", "elmbox"):    # dave gets from each machine to the new one and back
            self.assertIn(f.key_id(key("dave@cedarbox")), [f.key_id(k) for k in self.m[n]["accounts"]["dave"]["applied"]["keys"]])
        self.assertEqual(self.ask("birchbox", "check")["complete"], True)
        self.assertEqual(self.m["birchbox"]["told"], [("cedarbox joined your machines", False)])

    def test_nothing_keeps_the_code(self):
        code = self.code()
        self.start(code)
        self.assertIn(j.tidy(code), self.read("cedarbox", "etc/join.json"))
        self.run_join()
        self.pump()
        self.assertFalse(os.path.exists(self.path("cedarbox", "etc/join.json")))
        for d, _, names in os.walk(self.tmp):
            for name in names:
                with open(os.path.join(d, name), errors="replace") as fh:
                    text = fh.read()
                self.assertFalse(code in text or j.tidy(code) in text, os.path.join(d, name))

    def test_the_first_machine_of_a_group(self):
        """A single machine with no list yet: adding makes it the main one of two."""
        self.conf("mallory", "")
        with self.on("mallory") as cfg:
            code = adm.joining_action(cfg, "ada", {"op": "add", "box": "cedarbox"})["code"]
        self.join(code)
        want = {"mallory": IPS["mallory"], "cedarbox": IPS["cedarbox"]}
        self.assertEqual((self.boxes("mallory"), self.boxes("cedarbox")), (want, want))
        got = self.ask("mallory", "joining", "cedarbox")
        self.assertEqual(got["state"], "joined", got)

    def test_a_machine_that_is_off_is_named_and_catches_up(self):
        self.m["elmbox"]["down"] = True
        self.join()                      # said at once: Tailscale knows, nobody has to wait for its roster to get old
        got = self.state()
        self.assertEqual((got["state"], [(m["what"], m["machine"]) for m in got["missing"]]), ("incomplete", [("off", "elmbox")]), got)
        self.assertNotIn("cedarbox", self.boxes("elmbox"))
        self.m["elmbox"]["down"] = False
        for n in ("elmbox", "cedarbox", "birchbox"):
            self.sync(n)
        self.pump()
        self.assertEqual(self.state()["state"], "joined", self.state())

    def test_a_machine_on_an_older_version_is_named(self):
        """It ignores the list, and its roster has none of the new fields."""
        real = f.build_roster

        def build(box, *a, **kw):
            return real(box, *a, **(dict(kw, machines=None) if self.m[box]["old"] else kw))
        self.m["elmbox"]["old"] = True
        follow, say = adm.list_follow, adm.fed_say_links
        with mock.patch.object(f, "build_roster", build), \
                mock.patch.object(adm, "list_follow", lambda *a: False if self.here()["old"] else follow(*a)), \
                mock.patch.object(adm, "fed_say_links", lambda *a: None if self.here()["old"] else say(*a)):
            for n in self.LINKED:
                self.sync(n)
            self.join()
            got = self.state()
            self.assertEqual((got["state"], [(m["what"], m["machine"]) for m in got["missing"]]), ("incomplete", [("old", "elmbox")]), got)
            self.assertEqual(set(self.boxes("elmbox")), set(self.LINKED))
            self.m["elmbox"]["old"] = False       # updated: it takes the list over by itself
            for n in ("elmbox", "cedarbox", "birchbox"):
                self.sync(n)
            self.pump()
            self.assertEqual(self.state()["state"], "joined", self.state())

    def test_an_old_main_machine_changes_nothing(self):
        """No list in its roster: the others keep what they have."""
        before = {n: (self.boxes(n), self.pins(n)) for n in self.LINKED}
        real = adm.list_for_roster
        with mock.patch.object(adm, "list_for_roster", lambda *a: {} if self.cur[-1] == "birchbox" else real(*a)):
            for n in self.LINKED * 2:
                self.sync(n)
        self.assertEqual({n: (self.boxes(n), self.pins(n)) for n in self.LINKED}, before)

    def test_an_existing_group_stays_as_it_was_set_up(self):
        """The update alone: no machine is added, none removed, no key made for the owner account, not even where lists differ."""
        self.conf("oakbox", f"BOXES=birchbox={IPS['birchbox']} oakbox={IPS['oakbox']}\nBOX_ROLE=secondary\n")
        for n in self.LINKED * 2:
            self.sync(n)
        self.pump()
        self.assertEqual(set(self.boxes("oakbox")), {"birchbox", "oakbox"})
        self.assertEqual(set(self.boxes("birchbox")), set(self.LINKED))
        for n in self.LINKED:
            self.assertNotIn("key", self.m[n]["accounts"]["ada"], n)
            self.assertNotIn("applied", self.m[n]["accounts"]["ada"], n)

    def test_the_owner_accounts_ssh_follows_the_choice(self):
        self.join()
        for n in (*self.LINKED, "cedarbox") * 2:
            self.sync(n)

        def lets_in(n):
            return {k.split()[2] for k in (self.m[n]["accounts"]["ada"].get("applied") or {}).get("keys") or []}
        self.assertEqual(lets_in("cedarbox"), {f"ada@{n}" for n in self.LINKED})
        for n in self.LINKED:
            self.assertEqual(lets_in(n), set())
            self.assertIn("Host cedarbox", self.m[n]["accounts"]["ada"]["applied"]["ssh"])
        self.assertTrue(self.ask("birchbox", "owner-ssh", "cedarbox", on=True)["ok"])
        self.pump()
        for n in (*self.LINKED, "cedarbox") * 2:
            self.sync(n)
        for n in self.LINKED:
            self.assertEqual(lets_in(n), {"ada@cedarbox"})
        self.ask("birchbox", "owner-ssh", "cedarbox", on=False)
        self.pump()
        self.assertEqual([lets_in(n) for n in self.LINKED], [set()] * 3)

    def test_the_main_machine_is_off_for_a_while(self):
        code = self.code()
        self.start(code)
        self.m["birchbox"]["down"] = True

        def back():
            self.m["birchbox"]["down"] = self.naps < 5
        self.while_asleep = back
        self.run_join()
        self.pump()
        self.assertEqual(self.state()["state"], "joined")

    def test_the_answer_got_lost(self):
        """Recorded there, but the new machine never heard: it asks again and gets the same answer."""
        code, real, lost = self.code(), self.join_post, []

        def lossy(*a, **kw):
            ans = real(*a, **kw)
            if len(lost) < 2:
                lost.append(ans)
                return None, "it doesn't answer"
            return ans
        self.start(code)
        with mock.patch.object(j, "post", lossy):
            self.run_join()
        self.pump()
        self.assertEqual((self.state()["state"], self.state()["warnings"]), ("joined", []))
        self.assertEqual([k for k, _ in self.m["birchbox"]["events"]].count("machine_joined"), 1)

    def test_the_installer_checks_the_code_first(self):
        code = self.code(hours=0.5)
        with self.on("cedarbox"):
            doc, why = j.ask("check", code, "cedarbox", IPS["cedarbox"])
        self.assertTrue(doc["ok"], why)
        got = self.state()
        self.assertEqual((got["state"], [s["step"] for s in got["steps"]]), ("installing", ["code", "check"]))
        self.ahead += 2 * 3600      # the installation takes longer than the code was made for
        self.join(code)
        self.assertEqual(self.state()["state"], "joined")

    def test_checking_cant_keep_a_code_alive_for_ever(self):
        code = self.code(hours=1)
        for _ in range(12):
            with self.on("mallory"):
                j.ask("check", code, "cedarbox", IPS["mallory"])
            self.ahead += 2.5 * 3600
        self.start(code)
        self.run_join()
        self.assertEqual(self.result()["state"], "failed")
        self.assertNotIn("cedarbox", self.boxes("birchbox"))


class Attacks(Group):
    """docs/joining.md, "What could go wrong": one test per row."""

    def refused(self, frm, body):
        with self.on(frm):
            ans, _ = j.post(IPS["birchbox"], "8090", body)
        self.assertNotIn("proof", ans or {})
        self.assertEqual(set(self.boxes("birchbox")), set(self.LINKED))

    def request(self, code, frm, name="cedarbox", op="join", **kw):
        with self.on(frm):
            return j.make_request(op, code, name, kw.pop("ip", IPS[frm]), key=kw.pop("key", self.pub(frm)), key_path=adm.FED_KEY, **kw)

    def test_new_name_cannot_overwrite_a_pin_added_after_issuance(self):
        code = self.code()
        with self.on("birchbox"):
            adm.signers_edit(add={"cedarbox": self.pub("mallory")})
        self.start(code)
        self.run_join()
        self.assertEqual(self.result()["state"], "failed")
        self.assertEqual(self.pins("birchbox")["cedarbox"], f.key_id(self.pub("mallory")))
        self.assertNotIn("cedarbox", self.boxes("birchbox"))

    def test_replacement_refuses_a_changed_address_or_key(self):
        self.join()
        for field in ("ip", "key"):
            code = self.code(replace=True)
            with self.on("birchbox") as cfg:
                if field == "ip":
                    adm.boxes_write({**sb.boxes(cfg), "cedarbox": IPS["mallory"]})
                else:
                    adm.signers_edit(add={"cedarbox": self.pub("mallory")})
            before = self.pins("birchbox")
            with self.on("cedarbox"):
                answer, _ = j.ask("check", code, "cedarbox", IPS["cedarbox"])
            self.assertFalse(answer["ok"])
            self.assertIn("changed", answer["error"])
            self.assertEqual(self.pins("birchbox"), before)

    def test_a_name_and_an_address_are_not_enough(self):
        self.code()
        self.refused("cedarbox", self.request(j.new_code(IPS["birchbox"]), "cedarbox"))     # a guessed code
        self.assertIn("A wrong code was sent 1 time", self.state()["warnings"][0])

    def test_an_unknown_name_gets_the_same_answer_as_a_wrong_code(self):
        self.code()
        wrong = j.new_code(IPS["birchbox"])
        with self.on("mallory"):
            a = j.post(IPS["birchbox"], "8090", self.request(wrong, "mallory", "cedarbox"))
            b = j.post(IPS["birchbox"], "8090", self.request(wrong, "mallory", "pinebox"))
        self.assertEqual(a, b)

    def test_a_code_is_for_one_name(self):
        code = self.code()
        self.refused("mallory", self.request(code, "mallory", "mallory"))
        body = self.request(code, "mallory", "mallory")
        body["doc"] = body["doc"].replace('"name":"mallory"', '"name":"cedarbox"')
        self.refused("mallory", body)

    def test_an_expired_and_a_cancelled_code(self):
        for end in (lambda: setattr(self, "ahead", self.ahead + 5 * 3600), lambda: self.ask("birchbox", "cancel", "cedarbox")):
            code = self.code()
            end()
            self.start(code)
            self.run_join()
            self.assertEqual(self.result()["state"], "failed", self.result())
            self.assertFalse(os.path.exists(self.path("cedarbox", "etc/join.json")))
            self.assertEqual(set(self.boxes("birchbox")), set(self.LINKED))

    def test_a_recorded_request_sent_again_from_elsewhere(self):
        code = self.code()
        body = self.request(code, "cedarbox")
        with self.on("mallory"):
            ans, _ = j.post(IPS["birchbox"], "8090", body)
            doc = j.read_answer(code, "cedarbox", body, ans)
        self.assertEqual((doc["ok"], doc["final"]), (False, False))
        self.assertEqual(set(self.boxes("birchbox")), set(self.LINKED))
        self.join(code)                    # and it didn't use the code up
        self.assertEqual(self.state()["state"], "joined")
        before = self.read("birchbox", "etc/allowed_signers")
        with self.on("cedarbox"):         # the very same request again changes nothing
            j.post(IPS["birchbox"], "8090", body)
        self.assertEqual(self.read("birchbox", "etc/allowed_signers"), before)

    def test_two_computers_with_one_code(self):
        """A stolen stick: whoever is second is refused, and the owner account hears of it at once, once."""
        code = self.code()
        self.join(code)
        for _ in range(3):
            self.start(code, "mallory", name="cedarbox")
            self.run_join("mallory")
        self.assertEqual(self.result("mallory")["state"], "failed")
        self.assertIn("another computer used this code already", self.result("mallory")["text"])
        self.assertEqual(self.boxes("mallory"), {})
        self.assertEqual(self.pins("birchbox")["cedarbox"], f.key_id(self.pub("cedarbox")))
        self.assertEqual([t for t in self.m["birchbox"]["told"] if t[1]], [("Two computers used the code for cedarbox", True)])
        self.assertIn(IPS["mallory"], self.state()["warnings"][0])

    def test_two_computers_at_the_same_moment(self):
        code = self.code()
        import threading
        bodies = {n: self.request(code, n) for n in ("cedarbox", "mallory")}
        out = {}
        with self.on("birchbox") as cfg:
            def ask(n):
                out[n] = adm.handle_peer_join(cfg, "r", {"wire": bodies[n], "ip": IPS[n]})
            ts = [threading.Thread(target=ask, args=(n,)) for n in bodies]
            [t.start() for t in ts]
            [t.join() for t in ts]
        won = [n for n in out if j.read_answer(code, "cedarbox", bodies[n], out[n]["answer"])["ok"]]
        self.assertEqual(len(won), 1)
        self.assertEqual(self.boxes("birchbox")["cedarbox"], IPS[won[0]])
        self.assertEqual(self.pins("birchbox")["cedarbox"], f.key_id(self.pub(won[0])))

    def test_someone_on_a_linked_machine_has_the_code(self):
        """A friend's account there sends from that machine's address."""
        code = self.code()
        for frm in ("oakbox", "birchbox"):
            body = self.request(code, frm)
            with self.on(frm):
                ans, _ = self.join_post(IPS["birchbox"], "8090", body)
            self.assertFalse(j.read_answer(code, "cedarbox", body, ans)["ok"], frm)
        self.assertEqual(set(self.boxes("birchbox")), set(self.LINKED))

    def test_a_friends_account_cant_ask_for_a_code(self):
        with self.on("birchbox") as cfg:
            self.assertFalse(adm.shared_handle(cfg, "dave", {"action": "machines", "op": "add", "box": "cedarbox"})["ok"])
        self.assertNotIn("machines", adm.PORTAL_KEYS)
        box = sbtestenv.load_box()
        a = box.build_parser().parse_args(["machines", "add", "cedarbox"])
        with mock.patch.object(box.sb, "admin_users", lambda cfg: []), self.assertRaises(SystemExit) as e:
            a.fn(a)
        self.assertIn("only the owner", str(e.exception))

    def test_registering_someone_elses_key(self):
        code = self.code()
        for k in (self.pub("elmbox"), self.pub("birchbox"), "", "ssh-rsa AAAA"):
            body = self.request(code, "cedarbox", key=k)
            with self.on("cedarbox"):
                ans, _ = j.post(IPS["birchbox"], "8090", body)
            self.assertFalse(j.read_answer(code, "cedarbox", body, ans)["ok"], k)
        self.assertEqual(set(self.boxes("birchbox")), set(self.LINKED))

    def test_a_machine_that_pretends_to_be_the_main_one(self):
        """The new machine reaches someone else at that address: it believes nothing, keeps trying, and the code still works."""
        code = self.code()

        def impostor(body):
            guess = j.verifier(j.new_code(IPS["birchbox"]), "cedarbox")
            lst = {"machines": {"birchbox": {"ip": IPS["birchbox"], "key": f.key_id(self.pub("mallory")), "at": 1}}}
            return j.make_answer(guess, body, {"ok": True, "name": "cedarbox", "main": "birchbox", "key": f.key_id(self.pub("mallory")), "list": lst})
        self.m["birchbox"]["impostor"] = impostor
        self.start(code)
        self.naps = 0

        def later():
            self.assertEqual((self.boxes("cedarbox"), self.pins("cedarbox")), ({}, {}))
            if self.naps == 4:
                self.m["birchbox"]["impostor"] = None
        self.while_asleep = later
        self.run_join()
        self.pump()
        self.assertGreaterEqual(self.naps, 4)
        self.assertEqual(self.pins("cedarbox")["birchbox"], f.key_id(self.pub("birchbox")))

    def test_a_new_machine_gone_bad_cant_change_the_list(self):
        """cedarbox joined and belongs to someone else now: it says it is the main machine, with a list of its own."""
        self.join()

        def rogue(**kw):
            with self.on("cedarbox") as cfg:
                lst = j.make_list(self.boxes("cedarbox"), "cedarbox", adm.signers_keys(), adm.machine_key(), adm.book_load())
                lst["machines"]["mallory"] = {"ip": IPS["mallory"], "key": f.key_id(self.pub("mallory")), "at": int(time.time())}
                lst["removed"] = {j.short(self.pub("elmbox")): {"name": "elmbox", "at": int(time.time())}}
                doc = f.build_roster("cedarbox", "primary", {}, int(time.time() * 1000) + 1000, time.time(), machines={"list": lst}, **kw)
                adm.sb.write_json(adm.FED_ROSTER, f.wire(doc, adm.FED_KEY))
                self.assertTrue(cfg)
        rogue()
        for n in self.LINKED:
            self.sync(n)
        # ... and while the main machine is off, with a hand-over it made up
        self.m["birchbox"]["down"] = True
        self.ahead += 3 * 86400
        rogue(handover={"from": "birchbox", "at": int(time.time()) - 5, "id": "a" * 32})
        for n in ("oakbox", "elmbox"):
            self.sync(n)
            self.assertNotIn("mallory", self.boxes(n), n)
            self.assertIn("elmbox", self.boxes(n), n)
            with self.on(n):
                self.assertIn("hasn't said so", adm.fed_state()["applied"]["mains"])
        # it can't remove others by asking them either, nor make codes
        with self.on("cedarbox") as cfg:
            self.assertFalse(adm.power_ask(cfg, "oakbox", "unlinked")["ok"])
        self.assertEqual(set(self.boxes("oakbox")), {*self.LINKED, "cedarbox"})
        self.assertFalse(self.ask("cedarbox", "add", "mallory")["ok"])

    def claims(self, n, **kw):
        """Machine n turned bad: from now on its roster says it is the main machine."""
        with self.on(n):
            doc = f.build_roster(n, "primary", kw.pop("users", {}), int(time.time() * 1000), time.time(), **kw)
            adm.sb.write_json(adm.FED_ROSTER, f.wire(doc, adm.FED_KEY))

    def test_nobody_dissolves_the_group_from_the_main_machine(self):
        """`unlinked` is for a machine that follows the sender. The main one follows nobody, whatever a member claims."""
        self.join()
        for n in ("cedarbox", "elmbox"):
            self.claims(n)
            self.sync("birchbox")
            with self.on(n) as cfg:
                self.assertFalse(adm.power_ask(cfg, "birchbox", "unlinked")["ok"], n)
        self.assertEqual(set(self.boxes("birchbox")), {*self.LINKED, "cedarbox"})
        # a main machine that followed another one before: its old main machine can't do it either
        self.write("birchbox", "fed/machines.json", dict(sb.read_json(self.path("birchbox", "fed/machines.json")), main="oakbox"))
        with self.on("oakbox") as cfg:
            self.assertFalse(adm.power_ask(cfg, "birchbox", "unlinked")["ok"])
        self.sync("birchbox")
        self.assertEqual(sb.read_json(self.path("birchbox", "fed/machines.json"))["main"], "birchbox")

    def test_a_bad_machine_cant_hold_up_its_own_removal(self):
        """It claims the main role, isn't impressed by being told, and keeps publishing."""
        self.join()
        self.claims("cedarbox")
        for n in self.LINKED:
            self.sync(n)
        with self.on("oakbox"):
            self.assertIn("cedarbox also says it is the main machine; this machine goes on following birchbox", adm.fed_state()["applied"]["mains"])
        with mock.patch.object(adm, "unlinked_here", lambda *a: {"ok": False, "error": "\x1b[2J" + "no" * 500}):
            res = self.ask("birchbox", "remove", "cedarbox")
        self.assertNotIn("\x1b", "".join(res["left"]))
        self.assertLess(max(map(len, res["left"])), 500)
        self.pump()
        for n in self.LINKED:
            self.assertEqual(set(self.boxes(n)), set(self.LINKED), n)
            self.assertNotIn("cedarbox", self.pins(n), n)
            self.assertNotIn("cedarbox", json.dumps(self.m[n]["accounts"]["dave"]["applied"]), n)

    def test_accounts_and_settings_need_the_main_machines_word_too(self):
        """The main machine is off for 20 minutes, a member says it took over, with a friend of its own and other settings."""
        self.join()
        self.m["birchbox"]["down"] = True
        self.ahead += 1200
        before = self.conf("oakbox")
        self.claims("cedarbox", users={"evil": {"uid": 2050, "status": "active", "keys": [key("evil")]}}, settings={"TASKS_MAX": "1"},
                    handover={"from": "birchbox", "at": int(time.time()) - 5, "id": "a" * 32})
        self.sync("oakbox")
        self.assertEqual(set(self.m["oakbox"]["passwd"]), {"dave"})
        self.assertEqual(self.conf("oakbox")["TASKS_MAX"], before["TASKS_MAX"])

    def test_an_account_a_removed_machine_brought_in_is_suspended(self):
        self.join()
        self.m["oakbox"]["passwd"].update(evil=2050, dave=2000)
        reg = sb.read_json(self.path("oakbox", "users.json"))
        reg["users"]["evil"] = {"uid": 2050, "status": "active", "home_box": "cedarbox"}
        reg["users"]["dave"]["home_box"] = "cedarbox"        # the main machine's own friend: only its home is wrong
        self.write("oakbox", "users.json", reg)
        with mock.patch.object(adm, "stop_everything", lambda name: None):
            self.ask("birchbox", "remove", "cedarbox")
            self.pump()
        users = sb.read_json(self.path("oakbox", "users.json"))["users"]
        self.assertEqual((users["evil"]["status"], users["dave"]["status"], users["dave"]["home_box"]), ("suspended", "active", "birchbox"))

    def test_who_is_who_comes_from_the_signed_rosters(self):
        """What box's fed_pinned reads before a sign-in goes to another machine."""
        self.join()
        self.sync("birchbox")
        known, owners = self.path("birchbox", "fed/known_hosts"), self.path("birchbox", "fed/owner-accounts.json")
        self.assertEqual(sb.read_json(owners), dict.fromkeys(("cedarbox", "elmbox", "oakbox"), "ada"))
        self.assertEqual(os.stat(known).st_mode & 0o777, 0o644)
        self.ask("birchbox", "remove", "cedarbox")
        self.pump()
        self.assertEqual(sb.read_json(owners), dict.fromkeys(("elmbox", "oakbox"), "ada"))
    def fake_users(self, n, **recs):
        reg = sb.read_json(self.path(n, "users.json"))
        reg["users"].update({u: dict({"uid": 2000 + i, "status": "active"}, **r) for i, (u, r) in enumerate(sorted(recs.items()), 60)})
        self.m[n]["passwd"].update({u: r["uid"] for u, r in reg["users"].items()})
        self.write(n, "users.json", reg)

    def user(self, n, name):
        return sb.read_json(self.path(n, "users.json"))["users"][name]

    def test_friends_stay_when_an_old_main_machine_is_removed(self):
        """After an emergency take-over the main machine may still count a friend as a copy from the dead one."""
        self.join()
        for n in ("birchbox", "oakbox"):
            self.fake_users(n, zoe={"home_box": "cedarbox"})
        with mock.patch.object(adm, "stop_everything", lambda name: None):
            self.ask("birchbox", "remove", "cedarbox")
            self.pump()
        self.assertNotIn("home_box", self.user("birchbox", "zoe"))
        self.assertEqual((self.user("oakbox", "zoe")["status"], self.user("oakbox", "zoe")["home_box"]), ("active", "birchbox"))

    def test_an_account_somebody_turned_on_again_stays_on(self):
        self.join()
        self.fake_users("oakbox", evil={"home_box": "cedarbox"})
        with mock.patch.object(adm, "stop_everything", lambda name: None):
            self.ask("birchbox", "remove", "cedarbox")
            self.pump()
            self.assertEqual(self.user("oakbox", "evil")["status"], "suspended")
            reg = sb.read_json(self.path("oakbox", "users.json"))
            reg["users"]["evil"]["status"] = "active"
            self.write("oakbox", "users.json", reg)
            self.sync("oakbox")
        self.assertEqual(self.user("oakbox", "evil")["status"], "active")

    def test_an_account_a_replaced_machine_brought_in_is_suspended(self):
        self.join()
        self.fake_users("oakbox", evil={"home_box": "cedarbox", "created": int(time.time()) - 60})
        self.ahead += 60
        code = self.code(replace=True)
        self.m["mallory"]["down"], self.m["cedarbox"]["down"] = False, True
        with mock.patch.object(adm, "stop_everything", lambda name: None):
            self.start(code, "mallory", name="cedarbox")
            self.run_join("mallory")
            self.pump()
        self.assertEqual(self.user("oakbox", "evil")["status"], "suspended")

    def test_removing_names_a_machine_that_missed_the_move(self):
        self.join()
        with self.on("birchbox") as cfg:
            st = adm.fed_state()
            st["docs"]["oakbox"]["list_from"] = {"main": "cedarbox"}
            sb.write_json(adm.FED_STATE, st)
            said = " ".join(adm.removal_preview(cfg, "cedarbox")["warnings"])
            self.assertIn("oakbox still follows cedarbox", said)
            self.assertNotIn("elmbox", said)

    def test_a_used_code_gives_nothing_back(self):
        """The machine kept its code: from another address, or after a permission was taken away, it changes nothing."""
        code = self.code(owner_ssh=True)
        self.join(code)
        self.ask("birchbox", "owner-ssh", "cedarbox", on=False)
        for ip in (IPS["mallory"], IPS["cedarbox"]):
            body = self.request(code, "cedarbox", ip=ip)
            with self.on("cedarbox"):
                self.join_post(IPS["birchbox"], "8090", body, frm=self.name_at(ip))
        book = sb.read_json(self.path("birchbox", "fed/machines.json"))["machines"]["cedarbox"]
        self.assertEqual((book["ip"], book["owner_out"], self.boxes("birchbox")["cedarbox"]), (IPS["cedarbox"], False, IPS["cedarbox"]))

    def test_the_alarm_works_as_long_as_a_machine_tries(self):
        """A thief is first; the real machine was off and comes two days later."""
        code = self.code(hours=72)
        self.join(code, n="mallory", name="cedarbox")
        self.ahead += 2 * 86400
        self.sync("birchbox")
        self.start(code)
        self.run_join()
        self.assertIn("another computer used this code already", self.result()["text"])
        self.assertIn(("Two computers used the code for cedarbox", True), self.m["birchbox"]["told"])

    def test_one_odd_roster_stops_nobody(self):
        """... and neither does a serial from the far future outlive the machine that sent it."""
        self.join()
        for users, serial in (({"dave": "x"}, 1), ({}, 10**15)):
            with self.on("cedarbox"):
                doc = f.build_roster("cedarbox", "secondary", {}, int(time.time() * 1000) + serial, time.time())
                adm.sb.write_json(adm.FED_ROSTER, f.wire(dict(doc, users=users), adm.FED_KEY))
            for n in self.LINKED:
                self.sync(n)
                with self.on(n):
                    self.assertIn(adm.fed_state()["applied"]["err:cedarbox"], ("malformed", "a serial from the future"))
        # text that can't be stored, endless nesting, a hand-over to a list: the others are still read
        with self.on("cedarbox"):
            good = f.build_roster("cedarbox", "primary", {}, int(time.time() * 1000) + 5, int(time.time()))
            odd = f.sign(b"[" * 100000, adm.FED_KEY), f.wire(dict(good, handover={"to": ["x"]}), adm.FED_KEY), f.wire(dict(good, x="\ud800"), adm.FED_KEY)
        for w in ({"doc": "\ud800", "sig": "x"}, {"doc": "{}", "sig": "\ud800"}, {"doc": "[" * 100000, "sig": odd[0]}, odd[1], odd[2], 5):
            self.ahead += 1
            sb.write_json(self.path("cedarbox", "fed/roster.json"), w)
            self.sync("birchbox")
            self.sync("oakbox")
            with self.on("oakbox"):
                self.assertEqual(adm.fed_state()["docs"]["birchbox"]["serial"],
                                 json.loads(sb.read_json(self.path("birchbox", "fed/roster.json"))["doc"])["serial"], str(w)[:40])
        for k in f.ROSTER_DICTS:
            doc = f.build_roster("oakbox", "secondary", {}, 1, time.time())
            self.assertFalse(f.check_roster(dict(doc, **{k: "x"}), "oakbox", 0, time.time())[0], k)

    def test_first_contact_adds_no_trust_on_a_machine_that_joined(self):
        """A name in its list without a key is never believed for its address alone."""
        self.join()
        boxes = " ".join(f"{n}={ip}" for n, ip in {**self.boxes("cedarbox"), "mallory": IPS["mallory"]}.items())
        with self.on("cedarbox"):
            adm.sb.set_config({"BOXES": boxes})
        self.sync("cedarbox")
        self.assertNotIn("mallory", self.pins("cedarbox"))

    def test_the_new_machine_has_another_name_than_planned(self):
        res = self.start(self.code("pinebox"), name="cedarbox")
        self.assertTrue(res["ok"])          # it can't know; the main machine does
        self.while_asleep = lambda: self.naps > 3 and self.m["cedarbox"].update(gave_up=os.unlink(self.path("cedarbox", "etc/join.json")))
        self.run_join()
        self.assertEqual(set(self.boxes("birchbox")), set(self.LINKED))
        self.assertIn("doesn't accept this code for this machine's name", self.result()["text"])

    def test_the_main_role_moves_meanwhile(self):
        code = self.code()
        with self.on("birchbox") as cfg:
            self.assertIn("cedarbox is being added", adm.handover_not_ready(cfg, "birchbox", "oakbox"))
        self.write("birchbox", "fed/handover-state.json", {"to": "oakbox", "pending": True, "hid": "a" * 32, "at": int(time.time())})
        body = self.request(code, "cedarbox")
        with self.on("cedarbox"):
            ans, _ = j.post(IPS["birchbox"], "8090", body)
        doc = j.read_answer(code, "cedarbox", body, ans)
        self.assertEqual((doc["ok"], doc["final"]), (False, False))       # it waits: the move may be given up
        self.write("birchbox", "fed/handover-state.json", {"to": "oakbox", "done": 1, "hid": "a" * 32, "at": int(time.time())})
        self.conf("birchbox", f"BOXES={' '.join(f'{n}={i}' for n, i in self.boxes('birchbox').items())}\nBOX_ROLE=secondary\n")
        self.start(code)
        self.run_join()
        self.assertEqual(self.result()["state"], "failed")
        self.assertIn("on the main machine", self.result()["text"])
        self.assertNotIn("cedarbox", self.boxes("birchbox"))

    def test_the_list_after_the_main_role_moved(self):
        """oakbox takes the main role: the others take its list once birchbox says so, and only then."""
        self.join()
        hid, at = "b" * 32, int(time.time())
        for n, role, hs in (("oakbox", "primary", {"from": "birchbox", "state": "done", "switched": at, "hid": hid, "at": at}),
                            ("birchbox", "secondary", {"to": "oakbox", "done": at, "hid": hid, "at": at})):
            self.conf(n, f"BOXES={' '.join(f'{k}={i}' for k, i in self.boxes(n).items())}\nBOX_ROLE={role}\n")
            self.write(n, "fed/handover-state.json", hs)
        for _ in range(2):
            for n in (*self.LINKED, "cedarbox"):
                self.sync(n)
        for n in ("birchbox", "elmbox", "cedarbox"):
            self.assertEqual(sb.read_json(self.path(n, "fed/machines.json"))["main"], "oakbox", n)
        self.assertTrue(self.ask("oakbox", "remove", "cedarbox")["ok"])
        self.pump()
        self.assertEqual([set(self.boxes(n)) for n in self.LINKED], [set(self.LINKED)] * 3)


class Interrupted(Group):
    """The machine stops before every single lasting change; what comes after finishes the job or leaves nothing behind."""

    def crash_everywhere(self, n, act, settle, check):
        k = 0
        while True:
            self.doCleanups()
            self.setUp()
            state = self.before()
            self.budget = k
            try:
                act(state)
                done = True
            except Crash:
                done = False
            self.budget, self.cur = None, []
            for m in self.m.values():
                m["down"] = False
            settle(state)
            for name in (*self.LINKED, "cedarbox"):
                if len(self.boxes(name)) > 1:
                    self.sync(name)
            self.pump()
            check(k)
            if done:
                return k
            k += 1

    def before(self):
        code = self.code()
        self.start(code)
        return code

    def test_while_joining(self):
        def check(k):
            self.assertEqual(self.state()["state"], "joined", (k, self.state()))
            for n in (*self.LINKED, "cedarbox"):
                self.assertEqual(set(self.boxes(n)), {*self.LINKED, "cedarbox"}, (k, n))
            self.assertEqual(self.result()["state"], "joined", (k, self.result()))
        steps = self.crash_everywhere("cedarbox", lambda code: self.run_join(), lambda code: self.run_join(), check)
        self.assertGreater(steps, 12)

    def test_while_removing(self):
        self.before = lambda: self.join()

        def again(_):
            if "cedarbox" in self.boxes("birchbox"):
                self.assertTrue(self.ask("birchbox", "remove", "cedarbox")["ok"])

        def check(k):
            for n in self.LINKED:
                self.assertEqual(set(self.boxes(n)), set(self.LINKED), (k, n))
                self.assertNotIn("cedarbox", self.pins(n), (k, n))
        steps = self.crash_everywhere("birchbox", lambda _: self.ask("birchbox", "remove", "cedarbox"), again, check)
        self.assertGreater(steps, 6)


class Removing(Group):
    def test_removal_retries_without_cached_key_receipts(self):
        self.join(owner_ssh=True)
        for n in (*self.LINKED, "cedarbox") * 2:
            self.sync(n)
        for n in ("birchbox", "cedarbox"):
            self.assertTrue(self.m[n]["accounts"]["ada"]["applied"]["keys"])
            state = json.loads(self.read(n, "fed/state.json"))
            state["applied"].clear()
            self.write(n, "fed/state.json", state)
        self.assertTrue(self.ask("birchbox", "remove", "cedarbox")["ok"])
        def unavailable(pw, args, *a, **kw):
            if args == ["apply"] and pw.pw_name == "ada":
                return {"ok": False}
            return self.user_json(pw, args, *a, **kw)
        with mock.patch.object(adm, "user_json", unavailable):
            for n in ("birchbox", "cedarbox"):
                self.sync(n)
                with self.on(n):
                    self.assertTrue(adm.forget_waiting())
        for n in ("birchbox", "cedarbox"):
            self.sync(n)
            with self.on(n):
                self.assertFalse(adm.forget_waiting())
            for who in ("ada", "dave"):
                data = self.m[n]["accounts"][who]["applied"]
                if n == "cedarbox":
                    self.assertFalse(any(data.values()))
                else:
                    self.assertNotIn("cedarbox", json.dumps(data))


    def test_every_machine_forgets_it_and_it_stands_alone(self):
        self.join(owner_ssh=True)
        for n in (*self.LINKED, "cedarbox") * 2:
            self.sync(n)
        res = self.ask("birchbox", "remove", "cedarbox")
        self.assertTrue(res["ok"] and res["told"], res)
        self.pump()
        for n in self.LINKED:
            self.assertEqual(set(self.boxes(n)), set(self.LINKED), n)
            self.assertNotIn("cedarbox", self.pins(n))
            for who in ("dave", "ada"):
                a = self.m[n]["accounts"][who]
                self.assertEqual(a["forgot"], ["cedarbox"], (n, who))
                self.assertNotIn("cedarbox", json.dumps(a["applied"]), (n, who))
            with self.on(n):
                self.assertNotIn("cedarbox", adm.fed_state()["docs"])
        cfg = self.conf("cedarbox")
        self.assertEqual((cfg["BOXES"], cfg["BOX_ROLE"], self.pins("cedarbox")), ("", "primary", {}))
        for who in ("dave", "ada"):
            self.assertEqual(self.m["cedarbox"]["accounts"][who]["applied"], {"keys": [], "ssh": [], "known_hosts": []})
            self.assertEqual(set(self.m["cedarbox"]["accounts"][who]["forgot"]), set(self.LINKED))
        gone = self.ask("birchbox", "joining")["removed"]
        self.assertEqual([(r["name"], r["still_listed_on"]) for r in gone], [("cedarbox", [])])
        self.assertTrue(any("Tailscale" in x for x in gone[0]["left"]))

    def test_its_key_opens_nothing_afterwards(self):
        self.join()
        self.m["cedarbox"]["down"] = True          # taken away: it is never told
        res = self.ask("birchbox", "remove", "cedarbox")
        self.assertFalse(res["told"])
        self.pump()
        self.m["cedarbox"]["down"] = False
        with self.on("cedarbox") as cfg:
            for n in self.LINKED:
                self.assertFalse(adm.power_ask(cfg, n, "status")["ok"], n)
        self.sync("cedarbox")
        for n in self.LINKED * 2:
            self.sync(n)
        self.pump()
        for n in self.LINKED:
            self.assertEqual(set(self.boxes(n)), set(self.LINKED), n)

    def test_a_machine_that_was_off_forgets_it_later(self):
        self.join()
        self.m["elmbox"]["down"] = True
        self.ask("birchbox", "remove", "cedarbox")
        self.pump()
        self.assertEqual(self.ask("birchbox", "joining")["removed"][0]["still_listed_on"], ["elmbox"])
        self.m["elmbox"]["down"] = False
        self.sync("elmbox")
        self.pump()
        self.assertNotIn("cedarbox", self.boxes("elmbox"))
        self.sync("birchbox")
        self.assertEqual(self.ask("birchbox", "joining")["removed"][0]["still_listed_on"], [])

    def test_one_linked_by_hand(self):
        self.assertTrue(self.ask("birchbox", "remove", "elmbox")["ok"])
        self.pump()
        self.assertEqual([set(self.boxes(n)) for n in ("birchbox", "oakbox", "elmbox")], [{"birchbox", "oakbox"}] * 2 + [set()])
        self.assertNotIn("elmbox", self.pins("oakbox"))

    def test_the_last_other_machine(self):
        """With one machine left, its keys leave the accounts here too."""
        for n in ("elmbox", "oakbox"):
            self.ask("birchbox", "remove", n)
            self.pump()
        self.assertEqual(self.conf("birchbox")["BOXES"], "")
        self.sync("birchbox")
        self.assertEqual(self.m["birchbox"]["accounts"]["dave"]["applied"], {"keys": [], "ssh": [], "known_hosts": []})
        self.assertEqual(set(self.m["birchbox"]["accounts"]["dave"]["forgot"]), {"elmbox", "oakbox"})

    def test_a_list_changed_by_hand(self):
        """`box friends boxes` without a machine is as it was: it may be a moment's edit, so nothing is ended or refused for good."""
        with self.on("birchbox"):
            adm.sb.set_config({"BOXES": f"birchbox={IPS['birchbox']} oakbox={IPS['oakbox']}"})
        self.sync("birchbox")
        self.assertEqual(self.m["birchbox"]["accounts"]["dave"]["forgot"], [])
        self.assertIn("elmbox", self.pins("birchbox"))

    def test_set_up_again_under_the_same_name(self):
        self.join()
        self.assertTrue(self.ask("birchbox", "add", "cedarbox").get("linked"))      # not without --replace
        code = self.code(replace=True)
        # a new system on it: another key, another address
        self.m["mallory"]["down"], self.m["cedarbox"]["down"] = False, True
        self.start(code, "mallory", name="cedarbox")
        self.run_join("mallory")
        self.pump()
        for n in self.LINKED:
            self.assertEqual(self.boxes(n)["cedarbox"], IPS["mallory"], n)
            self.assertEqual(self.pins(n)["cedarbox"], f.key_id(self.pub("mallory")), n)
            self.assertEqual(self.m[n]["accounts"]["dave"]["forgot"], ["cedarbox"], n)     # the old one's T3 sessions end

    def test_t3_that_cant_be_asked_is_asked_again(self):
        """Also when a machine of the same name is added meanwhile."""
        self.join()
        real, deaf = self.user_json, [True]
        with mock.patch.object(adm, "user_json", lambda pw, args, payload=None, timeout=120:
                               {"ok": False} if deaf[0] and args == ["forget"] else real(pw, args, payload, timeout)):
            self.ask("birchbox", "remove", "cedarbox")
            self.pump()
            self.join(name="cedarbox", n="mallory", code=self.code())
            self.assertEqual(self.m["oakbox"]["accounts"]["dave"]["forgot"], [])
            deaf[0] = False
            self.sync("oakbox")
        self.assertEqual(self.m["oakbox"]["accounts"]["dave"]["forgot"], ["cedarbox"])
        self.assertIn("cedarbox", self.m["oakbox"]["accounts"]["dave"]["linked"])
        self.assertEqual(sb.read_json(self.path("oakbox", "fed/machines.json"))["forget"], {})

    def test_who_may_remove_what(self):
        self.assertIn("main machine", self.ask("oakbox", "remove", "elmbox")["error"])
        self.assertIn("Move that role first", self.ask("birchbox", "remove", "birchbox")["error"])
        self.assertFalse(self.ask("birchbox", "remove", "pinebox")["ok"])
        self.assertFalse(self.ask("birchbox", "remove-ask", "pinebox")["ok"])
        self.assertTrue(self.ask("birchbox", "remove-ask", "elmbox")["warnings"])

    def test_a_key_written_by_hand_is_named_never_deleted(self):
        """The removed machine says which keys are its own: it could name the owner account's laptop."""
        home = self.path("birchbox", "home/ada/.ssh")
        os.makedirs(home)
        with open(os.path.join(home, "authorized_keys"), "w") as fh:
            fh.write(key("laptop") + " ada@laptop\n")
        self.join()
        with self.on("birchbox"):
            st = adm.fed_state()
            st["docs"]["cedarbox"]["owner_keys"] = [f.key_print(key("laptop"))]
            adm.sb.write_json(adm.FED_STATE, st)
        left = self.ask("birchbox", "remove", "cedarbox")["left"]
        self.assertTrue(any("authorized_keys" in x for x in left), left)
        self.assertIn("ada@laptop", self.read("birchbox", "home/ada/.ssh/authorized_keys"))


class TheNewMachine(Group):
    def test_one_that_cant_join_says_why_and_keeps_no_code(self):
        code = self.code()
        self.assertIn("linked with", self.start(code, "oakbox")["error"])
        self.write("mallory", "users.json", {"users": {"kai": {"uid": 2001, "status": "active"}}})
        self.m["mallory"]["passwd"] = {"kai": 2001}
        self.assertIn("friends' accounts", self.start(code, "mallory")["error"])
        self.m["cedarbox"]["nix"] = {"BOXES": "x"}
        self.assertIn("NixOS configuration", self.start(code)["error"])
        self.assertIn("typing mistake", self.start("birchbox", "cedarbox")["error"])
        for n in ("oakbox", "mallory", "cedarbox"):
            self.assertFalse(os.path.exists(self.path(n, "etc/join.json")), n)
        self.assertEqual(self.state()["state"], "open")

    def test_it_gives_up_in_the_end(self):
        code = self.code()
        self.m["birchbox"]["down"] = True
        self.start(code)
        with mock.patch.object(adm, "TRY_S", (3600, 3600)):
            self.run_join()
        self.assertEqual(self.result()["state"], "failed")
        self.assertFalse(os.path.exists(self.path("cedarbox", "etc/join.json")))
        self.assertGreater(self.ahead, j.GIVE_UP_S - 3600)


class TheMainMachine(Group):
    def test_codes(self):
        for bad in ("", "9box", "Pine Box", "pine_box", "x" * 40, "pine-"):
            self.assertFalse(self.ask("birchbox", "add", bad)["ok"], bad)
        for h in (0.0001, 72):
            self.assertTrue(self.ask("birchbox", "add", "pinebox", hours=h)["ok"], h)
        for h in (-1, 73, "x"):
            self.assertFalse(self.ask("birchbox", "add", "pinebox", hours=h)["ok"], h)
        self.assertIn("main machine: birchbox", self.ask("oakbox", "add", "pinebox")["error"])
        self.assertIn("this machine", self.ask("birchbox", "add", "birchbox")["error"])
        self.m["birchbox"]["nix"] = {"BOXES": "x"}
        self.assertIn("NixOS configuration", self.ask("birchbox", "add", "pinebox")["error"])

    def test_a_new_code_ends_the_one_before(self):
        old, new = self.code(), self.code()
        self.start(old)
        self.while_asleep = lambda: os.unlink(self.path("cedarbox", "etc/join.json")) if self.naps == 2 else None
        self.run_join()
        self.assertNotIn("cedarbox", self.boxes("birchbox"))
        self.while_asleep = None
        self.join(new)
        self.assertEqual(self.state()["state"], "joined")

    def test_what_the_website_reads(self):
        code = self.code()
        view = self.read("birchbox", "fed/joins-view.json")
        self.assertTrue(json.loads(view)["open"])
        ver = sb.read_json(self.path("birchbox", "fed/joins.json"))["cedarbox"]["verify"]
        for secret in (code, j.tidy(code), *ver.values()):
            self.assertNotIn(secret, view)
        self.assertEqual(os.stat(self.path("birchbox", "fed/joins-view.json")).st_mode & 0o777, 0o640)
        self.assertEqual(os.stat(self.path("birchbox", "fed/joins.json")).st_mode & 0o777, 0o600)
        self.ask("birchbox", "cancel", "cedarbox")
        self.assertTrue(sb.read_json(self.path("birchbox", "fed/joins-view.json"))["open"])       # a machine that has it is told no
        self.ahead += adm.VERIFY_KEEP_S + 60
        self.sync("birchbox")
        self.assertFalse(sb.read_json(self.path("birchbox", "fed/joins-view.json"))["open"])

    def test_follow_is_only_for_a_machine_that_says_it_is_the_main_one(self):
        self.assertFalse(self.ask("oakbox", "follow", "elmbox")["ok"])
        self.assertTrue(self.ask("oakbox", "follow", "birchbox")["ok"])
        self.assertFalse(self.ask("birchbox", "follow", "oakbox")["ok"])


class Website(unittest.TestCase):
    """/api/peer/join of the real sharedbox-web handler: what a stranger's device can reach."""

    @classmethod
    def setUpClass(cls):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("sbweb_join", os.path.join(ROOT, "lib", "sharedbox-web"))
        cls.web = importlib.util.module_from_spec(importlib.util.spec_from_loader("sbweb_join", loader))
        loader.exec_module(cls.web)

    def post(self, body, ip="100.64.0.9", waiting=True, root=None):
        web, sent = self.web, []
        h = web.Handler.__new__(web.Handler)
        h.client_address, h.path, h.headers, h.rfile = (ip, 1), "/api/peer/join", {"Content-Length": str(len(body))}, io.BytesIO(body)
        h.send = lambda code, text, *a, **kw: sent.append((code, text))
        calls = []
        with mock.patch.object(web, "joins_waiting", lambda: waiting), mock.patch.object(web.core, "SELF_IP", "100.64.0.1"), \
                mock.patch.object(web.core, "spool_call", lambda req, wait: calls.append(req) or (root or {"ok": True, "answer": {"doc": "x"}})):
            h.do_POST()
        return sent[0][0], json.loads(sent[0][1]), calls

    def setUp(self):
        self.web.rate.clear()

    def test_it_isnt_there_unless_a_code_is_waiting(self):
        self.assertEqual(self.post(b"{}", waiting=False), (404, {"error": "not found"}, []))
        for ip in ("127.0.0.1", "::1", "100.64.0.1"):        # accounts on the main machine itself
            self.assertEqual(self.post(b"{}", ip=ip)[0], 404, ip)

    def test_root_gets_three_strings_and_the_address(self):
        code, ans, calls = self.post(json.dumps({"doc": "d" * 20000, "proof": "p", "sig": "s", "ip": "1.2.3.4", "action": "power"}).encode(),
                                     ip="::ffff:100.64.0.9")
        self.assertEqual((code, ans), (200, {"doc": "x"}))
        self.assertEqual(calls, [{"action": "peer-join", "ip": "100.64.0.9", "wire": {"doc": "d" * 16384, "proof": "p", "sig": "s"}}])
        self.assertEqual(self.post(b"{}", root={"ok": False, "error": "internal detail"})[1], {"error": "not accepted"})

    def test_a_stranger_cant_flood_root(self):
        self.assertEqual(self.post(b"[]")[0], 400)
        self.assertEqual(self.post(b"x" * 40000)[0], 413)
        codes = [self.post(b"{}")[0] for _ in range(70)]
        self.assertEqual((codes[0], codes[-1]), (200, 429))
        self.assertEqual(self.post(b"{}", ip="100.64.0.10")[0], 200)       # someone else isn't held up
        for others in ({"a", "b", "c"}, {"100.64.0.11"}):       # few at once, and one per address
            with mock.patch.object(self.web, "JOIN_ASKS", others):
                self.assertEqual(self.post(b"{}", ip="100.64.0.11")[0], 429)

    def test_a_body_that_never_ends_holds_no_place(self):
        web, clock = self.web, [0]

        class Slow:
            def read1(self, n):
                clock[0] += 4
                return b"x"
        h = web.Handler.__new__(web.Handler)
        h.rfile = Slow()
        with mock.patch.object(web.time, "monotonic", lambda: clock[0]), self.assertRaises(TimeoutError):
            h.read_by(100, 10)

    def test_who_reads_the_rosters_follows_the_list_at_once(self):
        m = sys.modules["sbwebmachines"]
        with tempfile.TemporaryDirectory() as d, mock.patch.object(sb, "CONF_PATH", os.path.join(d, "c")), \
                mock.patch.object(sb, "load_config", lambda path=None: REAL_LOAD(os.path.join(d, "c"))), mock.patch.object(m, "PEER_IPS", set()):
            for line, want in (("BOXES=a=100.64.0.1 b=100.64.0.9", True), ("BOXES=a=100.64.0.1", False)):
                with open(os.path.join(d, "c"), "w") as fh:
                    fh.write(line + "\n")
                os.utime(os.path.join(d, "c"), ns=(1, 1 + want))
                self.assertEqual(m.peer_allowed("100.64.0.9"), want)


class Commands(unittest.TestCase):
    def box(self, argv, answers, tty=False):
        box, sent = sbtestenv.load_box(), []
        a = box.build_parser().parse_args(argv)
        out = io.StringIO()
        with mock.patch.object(box.sb, "admin_users", lambda cfg: [box.ME.pw_name]), contextlib.redirect_stdout(out), \
                mock.patch.object(box, "admin_request", lambda req, wait, wipe=False: sent.append(req) or answers.pop(0)), \
                mock.patch.object(box.time, "sleep", lambda s: None), mock.patch.object(box.sys.stdin, "isatty", lambda: tty):
            try:
                a.fn(a)
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), sent

    def test_joined_with_something_missing_is_not_success(self):
        j_ = {"ok": True, "name": "cedarbox", "message": "x", "steps": [{"text": "The code was made."}], "missing": [], "warnings": []}
        gap = j.gap("off", "elmbox", "elmbox is off.")
        for last, want in (({"state": "joined"}, 0), ({"state": "incomplete", "missing": [gap]}, 3), ({"state": "expired"}, 1)):
            code, out, _ = self.box(["machines", "joining", "cedarbox", "--follow"], [dict(j_, state="open", waiting=True), dict(j_, waiting=False, **last)])
            self.assertEqual(code, want, last)
            self.assertEqual(out.count("The code was made."), 1)
            self.assertEqual("elmbox is off." in out, want == 3)

    def test_every_step_as_json(self):
        rows = [{"ok": True, "state": s, "waiting": s != "joined", "steps": [], "missing": []} for s in ("open", "open", "linking", "joined")]
        code, out, _ = self.box(["machines", "joining", "cedarbox", "--follow", "--json"], list(rows))
        self.assertEqual((code, [json.loads(ln)["state"] for ln in out.splitlines()]), (0, ["open", "linking", "joined"]))

    def test_removing_asks_first(self):
        ask = {"ok": True, "box": "cedarbox", "warnings": ["cedarbox loses its access."]}
        code, out, sent = self.box(["machines", "remove", "cedarbox"], [ask])
        self.assertIn("box machines remove cedarbox --yes", str(code))
        self.assertEqual([r["op"] for r in sent], ["remove-ask"])
        code, out, sent = self.box(["machines", "remove", "cedarbox", "--yes"], [ask, {"ok": True, "message": "Removed.", "left": ["a", "b"]}])
        self.assertEqual((code, [r["op"] for r in sent]), (0, ["remove-ask", "remove"]))
        self.assertIn("Left to do: b", out)


if __name__ == "__main__":
    unittest.main()
