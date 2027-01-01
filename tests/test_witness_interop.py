"""Both witnesses (the Cloudflare worker's own code in Node, and lib/sharedbox-witness) with the machines' real code:
setup, coded names, watch mode, a lost reply."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402
from test_successor import load_script  # noqa: E402
import sbcommon as sb  # noqa: E402
import sbfed  # noqa: E402
import sbsuccessor  # noqa: E402
import sbwitness as w  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
# a Durable Object's storage in memory, and an HTTP server in front of the worker's own entry point
SERVER = '''
import http from "node:http";
import worker, {SuccessorWitness} from "./share/witness/worker.js";
let auth = null; const keys = new Map(), kv = new Map();
const rows = (r) => ({toArray: () => r});
const exec = (q, ...a) => q.includes("SELECT json") ? rows(auth ? [{json: auth}] : [])
  : q.includes("SELECT pub_b64") ? rows(keys.has(a[0]) ? [{pub_b64: keys.get(a[0])}] : [])
  : q.includes("INTO authority") ? (auth = a[0], rows([])) : q.includes("INTO keys") ? (keys.set(a[0], a[1]), rows([])) : rows([]);
const env = {BOOTSTRAP_TOKEN: "one-time"};
const obj = new SuccessorWitness({storage: {sql: {exec}, get: async (k) => kv.get(k), put: async (k, v) => kv.set(k, v)}}, env);
env.WITNESS = {idFromName: () => 1, get: () => obj};
http.createServer(async (q, r) => {
  const parts = []; for await (const p of q) parts.push(p);
  const a = await worker.fetch(new Request("http://x" + q.url, {method: q.method, headers: q.headers, body: parts.length ? Buffer.concat(parts) : undefined}), env);
  r.writeHead(a.status, {"content-type": "application/json"}); r.end(await a.text());
}).listen(0, "127.0.0.1", function () { console.log(this.address().port); });
'''


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs OpenSSH")
class Machines(unittest.TestCase):
    """birchbox is the main machine, oakbox a linked one."""
    token = "one-time"

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.keys = {}
        for n in ("birchbox", "oakbox", "elmbox"):
            self.keygen(n)
            self.keys[n] = sbfed.key_id(sbfed.clean_key(Path(self.path(n) + ".pub").read_text()))
        self.signers = os.path.join(self.d, "witness_signers")
        self.url = self.start()

    def path(self, n):
        return os.path.join(self.d, n)

    def keygen(self, n):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"ada@{n}", "-f", self.path(n)], check=True)

    @unittest.skipUnless(shutil.which("node"), "needs Node")
    def start(self):
        p = subprocess.Popen(["node", "--input-type=module", "-e", SERVER], cwd=ROOT, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return f"http://127.0.0.1:{p.stdout.readline().strip()}"

    def register(self, names=("birchbox", "oakbox"), me="birchbox", **kw):
        return w.setup(self.url, me, {n: self.keys[n] for n in names}, "boot1", self.path(me), signers=self.signers,
                       token=kw.get("token", self.token), wait_s=kw.get("wait_s"), wait=0, sleep=lambda s: None)

    def node(self, name, boot="boot1"):
        return sbsuccessor.NodeState(name, boot, 0.0)

    def sender(self, name):
        def send(path, payload):
            return w.named(w.post(self.url, path, w.member_id(self.keys[name]), payload, self.path(name), signers=self.signers), self.keys)
        return send

    def test_setup_and_what_strangers_see(self):
        with self.assertRaises(w.WitnessError):
            self.register(me="nobody")
        self.assertEqual(self.register(), ["birchbox", "oakbox"])
        health = json.dumps(w.fetch(self.url, "/health"))
        self.assertNotIn("@", health)
        for n, k in self.keys.items():
            self.assertNotIn(n, health)
            self.assertNotIn(w.member_id(k), health)
        with self.assertRaises(urllib.error.HTTPError):     # a machine that isn't registered
            self.sender("elmbox")("/view", {})
        raw = w.post(self.url, "/view", w.member_id(self.keys["oakbox"]), {}, self.path("oakbox"), signers=self.signers)
        self.assertNotIn("box", json.dumps(raw))            # codes only, also for members
        self.assertEqual(self.sender("oakbox")("/view", {})["main"], "birchbox")
        # a machine added later; only the main machine can
        self.add_signer("elmbox")
        self.register(("birchbox", "oakbox", "elmbox"))
        self.assertEqual(sorted(self.sender("elmbox")("/view", {})["members"]), ["birchbox", "elmbox", "oakbox"])
        with self.assertRaises(w.WitnessError):
            self.register(me="oakbox")

    def add_signer(self, name):
        pass

    def test_another_witness_at_the_same_address_is_refused(self):
        self.register()
        w.write_signers(self.keys["elmbox"], self.signers)
        with self.assertRaisesRegex(w.WitnessError, "another key"):
            self.register()
        with self.assertRaisesRegex(ValueError, "signature"):
            self.sender("oakbox")("/view", {})
        os.unlink(self.signers)
        with self.assertRaisesRegex(ValueError, "no trusted"):
            self.sender("oakbox")("/view", {})

    def test_signed_grant_is_good_only_for_its_request_sender_path_and_boot(self):
        self.register()
        send = self.sender("birchbox")
        node = self.node("birchbox")
        node.sync_view(send("/view", {}), 0)
        original, replies = w.fetch, []

        def remember(*args):
            result = original(*args)
            replies.append(result)
            return result

        with mock.patch.object(w, "fetch", side_effect=remember):
            self.assertTrue(w.renew(node, send, lambda: 1)[1]["ok"])
        grant = replies[-1]
        binding = json.loads(grant["doc"])["binding"]
        with mock.patch.object(w, "fetch", return_value=grant):
            with self.assertRaisesRegex(ValueError, "does not match"):
                send("/renew", {"epoch": 1, "boot_id": node.boot_id})
            # Even a repeated request ID cannot bind another boot, sender or operation.
            with mock.patch.object(w.secrets, "token_hex", return_value=binding["id"]):
                for name, path, boot in [("birchbox", "/renew", "newboot"), ("oakbox", "/renew", node.boot_id),
                                         ("birchbox", "/view", node.boot_id)]:
                    with self.assertRaisesRegex(ValueError, "does not match"):
                        self.sender(name)(path, {"epoch": 1, "boot_id": boot})

    def test_wrong_endpoint_and_unbound_clients_cannot_mutate_authority(self):
        self.register()
        send = self.sender("birchbox")
        sender = w.member_id(self.keys["birchbox"])
        before = send("/view", {})
        request = {"epoch": 1, "boot_id": "newboot"}
        for extra in [{}, {"binding": {"sender": sender, "boot": "newboot", "path": "/view", "id": "a" * 64}}]:
            doc = sbfed.wire(dict(request, **extra), self.path("birchbox"), namespace=w.NAMESPACE)
            with self.assertRaises(urllib.error.HTTPError) as error:
                w.fetch(self.url, "/renew", json.dumps({"sender": sender, **doc}).encode())
            self.assertEqual(error.exception.code, 400)
            error.exception.close()
        self.assertEqual(send("/view", {}), before)
        denied = send("/renew", request)
        self.assertFalse(denied["ok"])
        self.assertEqual(send("/view", {})["counter"], before["counter"])
        self.assertTrue(send("/renew", dict(request, ack_token=denied["challenge"]))["ok"])

    def test_a_lost_reply_does_not_lock_the_main_machine_out(self):
        self.register()
        n, send = self.node("birchbox"), self.sender("birchbox")
        n.sync_view(send("/view", {}), 0)
        self.assertTrue(w.renew(n, send, lambda: 1)[1]["ok"])
        n.last_ack_token = "the reply that got lost"
        before = send("/view", {})["counter"]
        self.assertFalse(send("/renew", {"epoch": 1, "boot_id": "boot1", "ack_token": "x"})["ok"])
        self.assertEqual(send("/view", {})["counter"], before)      # asking alone renews nothing
        self.assertTrue(w.renew(n, send, lambda: 2)[1]["ok"])
        self.assertEqual(send("/view", {})["counter"], before + 1)

    def test_wait_is_shared_and_survives_membership_changes(self):
        self.register(wait_s=900)
        node, send = self.node("oakbox"), self.sender("oakbox")
        node.sync_view(send("/view", {}), 700)
        self.assertEqual(node.wait_s, 900)
        self.register()  # older machine updating the member list
        self.assertEqual(send("/view", {})["wait_s"], 900)
        self.assertFalse(node.candidate_ready(1301))
        self.assertTrue(node.candidate_ready(1600))
        self.register(wait_s=500)
        self.assertEqual(send("/view", {})["wait_s"], 600)

    def test_watching(self):
        self.register()
        daemon, log, clock = load_script("sharedbox-successor"), [], [700.0]
        birch, oak, bs, os_ = self.node("birchbox"), self.node("oakbox"), {}, {}

        def look(node, seen, name):
            return daemon.watch_pass(node, self.sender(name), seen, clock=lambda: clock[0], extra_wait=0, log=log.append)
        for _ in range(40):                     # the main machine reports in: nobody would take over
            clock[0] += 30
            look(birch, bs, "birchbox")
            look(oak, os_, "oakbox")
        self.assertEqual(log, [])
        for _ in range(60):                     # it goes silent: noted once, nothing moves
            clock[0] += 15
            look(oak, os_, "oakbox")
        self.assertEqual([(e["event"], e["from"]) for e in log], [("would_takeover", "birchbox")])
        self.assertEqual(self.sender("oakbox")("/view", {})["main"], "birchbox")
        self.assertFalse(oak.permit_until_mono > 0)
        # A standby switched on first cannot take over from an unfenced, watch-only main.
        send = self.sender("birchbox")
        self.assertFalse(send("/view", {})["managed"])
        self.assertTrue(w.renew(birch, send, lambda: clock[0], managed=True)[1]["ok"])
        self.assertTrue(send("/view", {})["managed"])
        self.assertTrue(send("/restart", {"epoch": 1, "duration_s": 60})["ok"])
        self.assertTrue(send("/view", {})["restarting"])
        look(birch, bs, "birchbox")
        view = send("/view", {})
        self.assertFalse(view["restarting"])
        self.assertFalse(view["managed"])


class Standalone(Machines):
    token = ""

    def start(self):
        mod = load_script("sharedbox-witness")
        self.keygen("witness")          # its comment says ada@witness
        self.allowed = os.path.join(self.d, "allowed")
        for n in ("birchbox", "oakbox"):
            self.add_signer(n)
        self.witness = mod
        return self.listen()

    def listen(self):
        mod = self.witness
        srv = ThreadingHTTPServer(("127.0.0.1", 0), mod.make_handler(mod.WitnessServer(self.path("state.json"), self.allowed, self.path("witness"))))
        self.server = srv
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}"

    def test_outage_fences_the_writer_and_restart_requires_a_new_full_wait(self):
        # Real signed HTTP, durable state and dropped connections, with only the elapsed time accelerated.
        now = [1000.0]
        self.witness.boottime = lambda: now[0]
        self.register()
        main, standby = self.node("birchbox"), self.node("oakbox")
        send, receive = self.sender(main.name), self.sender(standby.name)
        main.sync_view(send("/view", {}), now[0])
        sent, grant = w.renew(main, send, lambda: now[0], managed=True)
        self.assertTrue(main.on_witness_grant_or_renew(sent, grant, now[0]))
        view = receive("/view", {})
        standby.sync_view(view, now[0])
        self.server.shutdown()
        self.server.server_close()
        now[0] += main.permit_s
        with self.assertRaises(urllib.error.URLError):
            w.renew(main, send, lambda: now[0])
        self.assertTrue(main.must_fence(now[0]))
        now[0] += standby.wait_s
        self.assertTrue(standby.candidate_ready(now[0]))
        self.assertFalse(standby.is_active(now[0]))

        def take():
            return receive("/takeover", {"managed": True, "expected_epoch": view["epoch"], "expected_counter": view["counter"],
                                         "boot_id": standby.boot_id, "observed_wait_s": standby.observed_wait(now[0])})

        with self.assertRaises(urllib.error.URLError):
            take()
        self.url = self.listen()
        now[0] += standby.wait_s - 1
        self.assertFalse(take()["ok"])
        now[0] += 1
        granted = take()
        self.assertTrue(granted["ok"])
        self.assertTrue(standby.on_witness_grant_or_renew(now[0], granted, now[0]))
        self.assertTrue(standby.is_active(now[0]))
        _, refused = w.renew(main, send, lambda: now[0])
        self.assertFalse(refused["ok"])
        main.sync_view(refused, now[0])
        self.assertEqual(main.main, standby.name)
        self.assertTrue(main.must_fence(now[0]))

    def add_signer(self, name):
        with open(self.allowed, "a") as f:
            f.write(sbfed.signer_line(w.member_id(self.keys[name]), self.keys[name]) + "\n")


class Fleet(unittest.TestCase):
    """The main machine's roster carries the witness; the others follow it, but never arm themselves."""
    KEY = "ssh-ed25519 " + "A" * 68

    def test_roster(self):
        offer = {"url": "https://witness.example.net", "key": self.KEY, "watch": True}
        got = [sbfed.build_roster("birchbox", r, {}, 1, 1, witness=offer).get("witness") for r in ("primary", "secondary")]
        self.assertEqual(got, [offer, None])
        for bad in ({**offer, "url": "https://x\nBOX_ROLE=primary"}, {**offer, "key": 'ssh-ed25519 A command="x"'}, "x"):
            self.assertIsNone(w.clean_offer(bad))

    def test_follow(self):
        adm = sbtestenv.load_admin()
        import sbadminsuccessor as s
        offer = {"url": "https://witness.example.net", "key": self.KEY, "watch": True}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(w, "SIGNERS", d + "/signers"), \
                mock.patch.object(sb, "set_config") as conf, mock.patch.object(s, "_daemon") as daemon:
            self.assertEqual(adm.follow_witness({"SUCCESSOR_MODE": "active"}, offer), [])      # armed: left alone
            conf.assert_not_called()
            self.assertEqual(len(adm.follow_witness({}, offer)), 2)
            self.assertEqual(conf.call_args[0][0], {"SUCCESSOR_WITNESS": offer["url"], "SUCCESSOR_MODE": "watch"})
            now = {"SUCCESSOR_WITNESS": offer["url"], "SUCCESSOR_MODE": "watch"}
            daemon.reset_mock()
            self.assertEqual(adm.follow_witness(now, offer), [])
            daemon.assert_not_called()
            adm.follow_witness(now, {**offer, "watch": False})
            daemon.assert_called_with(False)
            adm.follow_witness(now, None)
            self.assertEqual(conf.call_args[0][0], {"SUCCESSOR_MODE": "off"})

    def test_arming_without_watch_and_site_is_refused(self):
        adm = sbtestenv.load_admin()
        cfg = dict(sb.DEFAULTS, BOXES="birchbox=100.64.0.1 oakbox=100.64.0.2", SUCCESSOR_WITNESS="https://witness.example.net")
        with mock.patch.object(adm, "fed_me", return_value="birchbox"), mock.patch.object(sb, "set_config") as conf:
            for op in ("on", "active"):
                self.assertFalse(adm.successor_action(cfg, {"op": op}, "ada")["ok"])
            conf.assert_not_called()

    def test_watching_never_decides_the_role(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(d + "/successor")
            Path(d, "successor", "authority.json").write_text('{"epoch": 2, "main": "oakbox"}')
            for mode, role in (("watch", "primary"), ("active", "secondary")):
                self.assertEqual(sbfed.role({"SUCCESSOR_MODE": mode, "BOX_ROLE": "primary"}, d, "birchbox"), role)


class Cloudflare(unittest.TestCase):
    def test_only_a_new_worker_brings_a_migration(self):
        for new in (True, False):
            self.assertEqual(b"new_sqlite_classes" in w.upload_body("code", "b", new), new)


if __name__ == "__main__":
    unittest.main()
