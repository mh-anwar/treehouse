"""Early warnings (lib/sbwarn.py): what counts as one, what never does, and who hears of it."""
import importlib.machinery
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import sbcommon as sb  # noqa: E402
import sbproblems as P  # noqa: E402
import sbreserve  # noqa: E402
import sbwarn as W  # noqa: E402

NOW, HOUR, DAY = 1_800_000_000, 3600, 86400
ON = {"WantRunning": True, "LoggedOut": False, "ControlURL": "https://controlplane.tailscale.com"}


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def running(expiry=None):
    return {"BackendState": "Running", "Self": {"KeyExpiry": expiry, "Online": True}}


EXPIRED = {"BackendState": "NeedsLogin", "AuthURL": "", "Self": {"KeyExpiry": iso(NOW - HOUR), "Expired": True, "Online": True}}


def kind(text):
    return (P.classify(text, "birchbox", "ada") or {}).get("kind")


class Tailscale(unittest.TestCase):
    def one(self, status, prefs=ON, link=""):
        got = W.tailscale_problems(status, prefs, NOW, link)
        return got[0][1] if got else ""

    def test_a_sign_in_that_runs_out_soon(self):
        self.assertEqual((self.one(running()), self.one(running(iso(NOW + 30 * DAY)))), ("", ""))
        soon, now = self.one(running(iso(NOW + 20 * DAY))), self.one(running(iso(NOW + 2 * DAY)))
        self.assertIn("https://login.tailscale.com/admin/machines", soon)
        self.assertIn("Disable key expiry", soon)
        self.assertEqual((kind(soon), kind(now)), ("sign-in-ends", "sign-in-ends"))
        self.assertNotEqual(P.classify(soon, "b", "ada")["key"], P.classify(now, "b", "ada")["key"])   # said once more
        self.assertEqual(soon, W.tailscale_problems(running(iso(NOW + 20 * DAY)), ON, NOW + 5 * HOUR)[0][1])   # one text
        self.assertNotIn("tailscale.com", self.one(running(iso(NOW + DAY)), dict(ON, ControlURL="https://hs.example.net")))

    def test_signed_out_is_a_problem_only_when_nobody_wanted_it(self):
        self.assertEqual(kind(self.one(EXPIRED)), "signed-out")
        self.assertIn("Open https://login.tailscale.com/a/1", self.one(EXPIRED, link="https://login.tailscale.com/a/1"))
        off = {"WantRunning": False, "LoggedOut": True}
        for state, prefs in (("NeedsLogin", off), ("Stopped", dict(off, LoggedOut=False)), ("NoState", ON), ("", {})):
            self.assertEqual(self.one({"BackendState": state}, prefs), "", state)

    def test_a_link_is_asked_for_only_when_signed_out(self):
        asked = []

        def api(what, method="GET", st=dict(EXPIRED)):
            if method == "POST":
                asked.append(what)
                st["AuthURL"] = "https://login.tailscale.com/a/abc"
            return ON if what == "prefs" else st
        self.assertEqual((W.sign_in_link(api, wait=lambda s: None), asked), ("https://login.tailscale.com/a/abc", ["login-interactive"]))
        self.assertEqual(W.sign_in_link(lambda what, method="GET": ON if what == "prefs" else running()), "")
        self.assertEqual(W.sign_in_link(lambda *a: dict(EXPIRED, WantRunning=True, AuthURL="javascript:x")), "")
        self.assertEqual(W.tailscale_api("prefs", path="/nonexistent/sock"), {})


class Person(unittest.TestCase):
    """Only the owner can click: no agent is started for it, and they hear of it once, after two checks."""
    TEXT = "this machine's Tailscale sign-in runs out soon (2027-02-01): ..."

    def merged(self, since):
        known = P.observe({}, P.health_seen([self.TEXT], "birchbox", "ada", since), since)
        return P.merge({"birchbox": list(P.observe(known, P.health_seen([self.TEXT], "birchbox", "ada", NOW), NOW).values())})

    def test_asked_after_two_checks_never_an_agent(self):
        new, old = self.merged(NOW), self.merged(NOW - HOUR)
        self.assertEqual((P.plan(old, [], NOW), P.for_owner(new, [], NOW)), ("", []))
        self.assertEqual([why for _, why in P.for_owner(old, [], NOW)], ["person"])
        self.assertEqual(len(P.view(old, [], NOW)["yours"]), 1)
        over = {k: dict(p, on=[]) for k, p in old.items()}
        self.assertEqual((P.for_owner(over, [], NOW), P.view(over, [], NOW)["yours"]), ([], []))

    def test_the_words(self):
        for k in P.PERSON:
            for own in (False, True):
                title, text = P.plain(k, "oakbox", own_server=own)
                self.assertLess(len(title), 61, title)
                self.assertTrue(text.startswith(title), text)
                self.assertEqual("login.tailscale.com" in text, not own)
        self.assertIn("Open https://x.example/a and sign in.", P.plain("signed-out", "oakbox", link="https://x.example/a")[1])


class Drives(unittest.TestCase):
    FACTS = {"dataDisks": [{"mountPoint": "/data", "uuid": "1111-2222"}], "drives": ["/data"]}
    TABLE = sbreserve.mounts("22 1 259:2 / / rw - ext4 /dev/nvme0n1p2 rw\n30 22 8:1 / /data rw - ext4 /dev/sda1 rw\n")

    def look(self, table, free=500, files=0, there=False, root="259:2"):
        return W.drive_problems(self.FACTS, table, lambda p: ["x"] * files, lambda p: (free << 30, 1000 << 30),
                                lambda p: there, root)

    def test_a_drive_that_is_not_mounted(self):
        self.assertEqual(self.look(self.TABLE), [])
        [(level, text)] = self.look(self.TABLE[:1])
        self.assertEqual((level, kind(text)), ("red", "drive-missing"))
        self.assertIn("isn't found", text)
        self.assertNotIn("already", text)
        self.assertIn("plugged in", self.look(self.TABLE[:1], there=True)[0][1])
        self.assertIn("some already has", self.look(self.TABLE[:1], files=3)[0][1])
        other = text.replace("/data", "/films")
        self.assertNotEqual(P.classify(text, "b", "ada")["key"], P.classify(other, "b", "ada")["key"])

    def test_a_drive_that_fills_up(self):
        [(_, text)] = self.look(self.TABLE, free=20)
        self.assertEqual(kind(text), "drive-full")
        self.assertEqual(self.look(self.TABLE, free=60), [])               # 6%
        self.assertEqual(self.look(self.TABLE, free=20, root="8:1"), [])   # a folder of the system's own disk
        ro = [(*m[:4], ["ro"]) if m[0] == "/data" else m for m in self.TABLE]
        self.assertEqual(self.look(ro, free=0), [])


class Passphrase(unittest.TestCase):
    FACTS = {"asksAtStart": [{"name": "cryptroot", "device": "/dev/sda2"}]}

    def test_only_with_restarts_nobody_is_there_for(self):
        cfg = {"SCHEDULED_REBOOT_DAYS": "Wed,Sun", "UPDATE_REBOOT": "night", "REBOOT_TIME": "04:00"}
        [(_, text)] = W.passphrase_problems(self.FACTS, cfg, lambda d: False)
        self.assertIn("04:00 (every Wed, Sun and after updates)", text)
        self.assertEqual(kind(text), "passphrase")
        for facts, conf, itself in ((self.FACTS, {"SCHEDULED_REBOOT_DAYS": "", "UPDATE_REBOOT": "off"}, False),
                                    ({}, cfg, False), (self.FACTS, cfg, True)):
            self.assertEqual(W.passphrase_problems(facts, conf, lambda d: itself), [])

    def test_a_drive_the_computers_chip_opens(self):
        def luks(version, tokens):
            body = json.dumps({"keyslots": {}, "tokens": tokens}).encode()
            f = tempfile.NamedTemporaryFile(dir=sbtestenv.TMP, delete=False)
            f.write((b"LUKS\xba\xbe" + version.to_bytes(2, "big") + (16384).to_bytes(8, "big")).ljust(4096, b"\0") + body.ljust(12288, b"\0"))
            f.close()
            return f.name
        self.assertTrue(W.unlocks_itself(luks(2, {"0": {"type": "systemd-tpm2", "keyslots": ["1"]}})))
        self.assertFalse(W.unlocks_itself(luks(2, {"0": {"type": "systemd-tpm2", "tpm2-pin": True}})))   # and a PIN to type
        self.assertFalse(W.unlocks_itself(luks(2, {"0": {"type": "systemd-recovery"}})))
        self.assertFalse(W.unlocks_itself(luks(2, {})))
        self.assertFalse(W.unlocks_itself(luks(1, {})))
        self.assertFalse(W.unlocks_itself("/nonexistent"))


class Stuck(unittest.TestCase):
    def test_the_same_wait_all_along_not_a_busy_one(self):
        st = {}
        for i in range(5):   # one waits for one answer; one reads all the time and is seen waiting each time
            st = W.stuck_step(st, {"7.100": [42, "rsync", 0], "8.200": [1000 + i, "du", 0]}, NOW + i * 300)
        got = W.stuck_problems({"ts": NOW + 1200, "threads": st}, NOW + 1210)
        self.assertEqual(len(got), 1)
        self.assertIn("rsync (root)", got[0][1])
        self.assertNotIn("du (", got[0][1])
        self.assertEqual(kind(got[0][1]), "stuck")
        self.assertEqual(W.stuck_problems({"ts": NOW + 1200, "threads": st}, NOW + 9000), [])   # an old look says nothing
        self.assertEqual(W.stuck_problems({"ts": NOW + 300, "threads": W.stuck_step({}, {"7.1": [4, "rsync", 0]}, NOW)}, NOW + 300), [])

    def test_reading_proc(self):
        d = tempfile.mkdtemp(dir=sbtestenv.TMP)

        def task(pid, name, state, flags=0x400000, wchan="folio_wait_bit"):
            t = os.path.join(d, str(pid), "task", str(pid))
            os.makedirs(t)
            rest = [state, "1", "1", "1", "0", "-1", str(flags)] + ["0"] * 12 + ["555"] + ["0"] * 20
            for f, text in (("stat", f"{pid} ({name}) " + " ".join(rest)), ("wchan", wchan),
                            ("status", "Uid:\t1000\t1000\nvoluntary_ctxt_switches:\t5\nnonvoluntary_ctxt_switches:\t2\n")):
                with open(os.path.join(t, f), "w") as fh:
                    fh.write(text)
        task(10, "my (odd) name", "D")
        task(11, "sleeper", "S")
        task(12, "kworker/0:1", "D", 0x200000 | 0x40)
        task(13, "make", "D", wchan="wait_for_vfork_done")
        self.assertEqual(W.waiting(d), {"10.555": [7, "my (odd) name", 1000]})


class Memory(unittest.TestCase):
    def test_again_and_again(self):
        ev = [(NOW - i * HOUR, "earlyoom_kill", "ada", "node") for i in range(3)]
        [(level, text)] = W.memory_problems(ev + [(NOW, "oomd_kill", "bob", "memory pressure")])
        self.assertEqual((level, kind(text)), ("yellow", "memory"))
        self.assertIn("node (ada), programs (bob)", text)
        self.assertEqual(W.memory_problems([ev[0]] * 40), [])        # one bad moment, however many
        self.assertEqual(W.memory_problems([(t, "oom_kill", u, "node (limit)") for t, _, u, _ in ev]), [])   # a job's own limit


class Connect(unittest.TestCase):
    def answer(self, status, linked=True, **more):
        return W.connect_answer(json.dumps({"linked": linked, "reachability": {"status": status, **more}}))

    def test_t3s_own_answer(self):
        self.assertEqual(self.answer("reachable"), {"ok": True, "cause": ""})
        self.assertEqual(self.answer("unreachable", cause="no_connector"), {"ok": False, "cause": "no_connector"})
        for none in (self.answer("unreachable", linked=False), self.answer("later"), W.connect_answer("not json"), W.connect_answer("{}")):
            self.assertIsNone(none)

    def test_only_after_an_hour_and_while_it_is_asked(self):
        acct = {"connect": {"ok": False, "cause": "no_connector", "ts": NOW, "since": NOW - 2 * HOUR}}
        [(_, text)] = W.connect_problems(acct, NOW + 60)
        self.assertEqual(kind(text), "t3-connect")
        self.assertEqual(W.connect_problems({"connect": dict(acct["connect"], since=NOW - 600)}, NOW), [])
        self.assertEqual(W.connect_problems(acct, NOW + 5 * HOUR), [])
        self.assertEqual(W.connect_problems({}, NOW), [])

    def test_what_root_keeps(self):
        _l = importlib.machinery.SourceFileLoader("sbjanitor_connect", os.path.join(HERE, "..", "lib", "sharedbox-janitor"))
        j = importlib.util.module_from_spec(importlib.util.spec_from_loader(_l.name, _l))
        _l.exec_module(j)
        bad = {"state": "running", "connect": {"ok": False, "cause": "timeout"}}
        first = j.connect_record(bad, None, NOW)
        self.assertEqual(j.connect_record(bad, first, NOW + 600), dict(first, ts=NOW + 600))   # since stays
        self.assertEqual(j.connect_record({"state": "running"}, first, NOW + 600), first)      # not asked this time
        self.assertIsNone(j.connect_record({"state": "asleep"}, first, NOW))
        self.assertIsNone(j.connect_record({"state": "running", "connect": None}, first, NOW))
        for c, ok in ((None, True), ({"ok": True, "cause": ""}, True), ({"ok": 1, "cause": ""}, False),
                      ({"ok": False, "cause": "<b>"}, False), ("x", False)):
            self.assertEqual(bool(j.valid_connect(c)), ok, c)


class Together(unittest.TestCase):
    def test_one_that_fails_never_stops_the_others_and_maintenance_is_quiet(self):
        cfg = sb.load_config()
        with mock.patch.object(W, "tailscale_api", side_effect=KeyError("bug")), \
                mock.patch.object(W, "facts", lambda: Passphrase.FACTS), mock.patch.object(W, "unlocks_itself", lambda d: False):
            self.assertEqual([kind(t) for _, t in W.warnings(sb, cfg, NOW)], ["passphrase"])
        asked = []
        with mock.patch.object(W, "tailscale_api", lambda *a: asked.append(a) or {}), mock.patch.object(W, "facts", dict):
            W.warnings(sb, cfg, NOW, maintenance=True)
        self.assertEqual(asked, [])

    def test_every_new_kind_is_known_everywhere(self):
        kinds = {k for _, k, _, _ in P.KINDS}
        self.assertLessEqual(set(P.PERSON) | set(P.UNFIT) - {"break-in"}, kinds)
        with open(os.path.join(HERE, "..", "share", "crash-review", "PROBLEMS.md")) as f:
            rules = f.read()
        for k in ("drive-missing", "drive-full", "drive-trouble", "passphrase", "stuck", "memory", "t3-connect"):
            self.assertRegex(rules, rf"kind: {re.escape(k)}\b", "the agent's rules say nothing about it")


if __name__ == "__main__":
    unittest.main()
